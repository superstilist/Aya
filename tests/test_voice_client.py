"""Tests for voice, TTS, transcription, image-gen, and live-call fallback."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from aya.env_config import VoiceSettings, get_voice_settings
from aya.media import processor
from aya.media.voice_client import LiveCallSession, VoiceClient


def _settings(**overrides) -> VoiceSettings:
    base = {
        "endpoint": "http://127.0.0.1:2048/v1",
        "api_key": "",
        "live_model": "gemini-4-live",
        "live_fallback": "gemini-3.8-live",
        "image_model": "gemini-3.1-flash-lite-image",
        "tts_model": "gemini-3.8-flash-tts",
        "transcribe_model": "gemini-3.5-transcribe",
    }
    base.update(overrides)
    return VoiceSettings(**base)


def test_voice_settings_urls() -> None:
    s = _settings()
    assert s.base_url == "http://127.0.0.1:2048/v1"
    assert s.speech_url == "http://127.0.0.1:2048/v1/audio/speech"
    assert s.transcriptions_url == "http://127.0.0.1:2048/v1/audio/transcriptions"
    assert s.images_url == "http://127.0.0.1:2048/v1/images/generations"
    assert (
        s.live_ws_url
        == "ws://127.0.0.1:2048/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
    )

    loaded = get_voice_settings({})
    assert loaded.live_model == "gemini-4-live"
    assert loaded.live_fallback == "gemini-3.8-live"
    assert loaded.image_model == "gemini-3.1-flash-lite-image"
    assert loaded.tts_model == "gemini-3.8-flash-tts"
    assert loaded.transcribe_model == "gemini-3.5-transcribe"


def test_live_call_session_falls_back_to_38_live() -> None:
    attempts: list[str] = []

    class FakeWS:
        def __init__(self, fail_setup: bool) -> None:
            self.fail_setup = fail_setup
            self.sent: list[str] = []
            self.closed = False

        async def send(self, data: str) -> None:
            self.sent.append(data)
            parsed = json.loads(data)
            model = parsed["setup"]["model"]
            attempts.append(model)

        async def recv(self) -> str:
            if self.fail_setup:
                return json.dumps({"error": "gemini-4-live unavailable"})
            return json.dumps({"setupComplete": {}})

        async def close(self) -> None:
            self.closed = True

    sockets = [FakeWS(fail_setup=True), FakeWS(fail_setup=False)]

    async def fake_connect(url: str, **kwargs):
        return sockets.pop(0)

    session = LiveCallSession(_settings(), system_instruction="Be Aya")
    with patch("websockets.connect", side_effect=fake_connect):
        active = asyncio.run(session.connect())

    assert attempts == ["models/gemini-4-live", "models/gemini-3.8-live"]
    assert active == "gemini-3.8-live"
    assert session.active_model == "gemini-3.8-live"
    asyncio.run(session.close())


def test_voice_client_tts_transcribe_and_image(tmp_path: Path) -> None:
    client = VoiceClient(_settings())

    audio_file = tmp_path / "sample.ogg"
    audio_file.write_bytes(b"OggS-fake")

    mock_http = MagicMock()
    mock_http.__enter__ = MagicMock(return_value=mock_http)
    mock_http.__exit__ = MagicMock(return_value=False)
    mock_http.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {"text": "hello user", "language": "en"},
    )
    with patch("aya.media.voice_client._sync_http_client", return_value=mock_http):
        res = client.transcribe_file(audio_file)
    assert res["text"] == "hello user"
    assert res["model"] == "gemini-3.5-transcribe"

    mock_async = AsyncMock()
    mock_async.__aenter__ = AsyncMock(return_value=mock_async)
    mock_async.__aexit__ = AsyncMock(return_value=False)
    mock_async.post.return_value = MagicMock(
        status_code=200,
        content=b"ID3-mp3-bytes",
    )
    with patch("aya.media.voice_client._async_http_client", return_value=mock_async):
        tts_bytes = asyncio.run(client.asynthesize_speech("Hi!"))
    assert tts_bytes == b"ID3-mp3-bytes"

    img_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
    mock_async_img = AsyncMock()
    mock_async_img.__aenter__ = AsyncMock(return_value=mock_async_img)
    mock_async_img.__aexit__ = AsyncMock(return_value=False)
    mock_async_img.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {"data": [{"b64_json": img_b64}]},
    )
    with patch("aya.media.voice_client._async_http_client", return_value=mock_async_img):
        img = asyncio.run(client.agenerate_image("a cat", output_dir=tmp_path))
    assert img["model"] == "gemini-3.1-flash-lite-image"
    assert Path(img["path"]).is_file()


def test_processor_transcribe_uses_gemini_transcribe_and_raises_media_error(
    tmp_path: Path,
) -> None:
    import pytest

    audio_file = tmp_path / "voice.ogg"
    audio_file.write_bytes(b"OggS")

    fake_client = MagicMock()
    fake_client.settings = _settings()
    fake_client.transcribe_file.return_value = {
        "text": "from gemini transcribe",
        "language": "en",
        "model": "gemini-3.5-transcribe",
    }
    with patch("aya.media.voice_client.get_voice_client", return_value=fake_client):
        out = processor.transcribe(audio_file)
    assert out["text"] == "from gemini transcribe"
    assert out["model"] == "gemini-3.5-transcribe"

    fake_client.transcribe_file.side_effect = RuntimeError("router down")
    with (
        patch("aya.media.voice_client.get_voice_client", return_value=fake_client),
        pytest.raises(processor.MediaError, match="router down"),
    ):
        processor.transcribe(audio_file)


def test_call_bridge_playback_uses_microphone_and_streams_audio() -> None:
    import types

    from aya.telegram.call_bridge import TelegramCallBridge

    stream_configs: list[tuple[str, Any]] = []
    sent_frames: list[tuple[int, int, bytes]] = []
    sent_audio: list[tuple[bytes, str]] = []
    sent_texts: list[str] = []

    class FakeAudioDesc:
        def __init__(self, source, sample_rate, channels, inp, keep_open):
            self.media_source = source
            self.sample_rate = sample_rate
            self.channel_count = channels

    class FakeMediaDesc:
        def __init__(self, microphone=None, speaker=None, camera=None, screen=None):
            self.microphone = microphone
            self.speaker = speaker

    class FakeFrame:
        def __init__(self, data: bytes):
            self.data = data

    class FakeNTG:
        def __init__(self):
            self.frames_cb = None
            self.conn_cb = None

        @staticmethod
        def get_protocol():
            return types.SimpleNamespace(library_versions=["8.0.0", "13.0.0"])

        def on_signaling_data(self, cb):
            pass

        def on_frames(self, cb):
            self.frames_cb = cb

        def on_connection_change(self, cb):
            self.conn_cb = cb

        async def create_p2p_call(self, uid):
            pass

        async def set_stream_sources(self, uid, mode, desc):
            stream_configs.append((mode, desc))

        async def skip_exchange(self, uid, key, outgoing):
            pass

        async def connect_p2p(self, uid, servers, versions, p2p_allowed, params):
            pass

        async def send_external_frame(self, uid, dev, data, frame_data):
            sent_frames.append((uid, dev, data))

        async def stop(self, uid):
            pass

    fake_ntgcalls = types.SimpleNamespace(
        NTgCalls=FakeNTG,
        StreamMode=types.SimpleNamespace(CAPTURE="CAPTURE", PLAYBACK="PLAYBACK"),
        StreamDevice=types.SimpleNamespace(MICROPHONE=0, SPEAKER=1),
        MediaSource=types.SimpleNamespace(EXTERNAL="EXTERNAL"),
        AudioDescription=FakeAudioDesc,
        MediaDescription=FakeMediaDesc,
        FrameData=lambda: object(),
        RTCServer=lambda *a: a,
    )

    class FakeLive:
        def __init__(self, **kwargs):
            self._recv_count = 0

        async def connect(self):
            return "gemini-4-live"

        async def send_turns(self, turns, turn_complete=False):
            pass

        async def send_text(self, text, end_of_turn=True):
            sent_texts.append(text)

        async def send_audio(self, data, mime_type="audio/pcm;rate=16000"):
            sent_audio.append((data, mime_type))

        async def receive(self):
            self._recv_count += 1
            if self._recv_count == 1:
                pcm = b"\x01\x02" * 240
                return {
                    "serverContent": {
                        "modelTurn": {
                            "parts": [
                                {"inlineData": {"data": base64.b64encode(pcm).decode("ascii")}}
                            ]
                        }
                    }
                }
            await asyncio.sleep(0.5)
            return {}

        async def close(self):
            pass

    import sys

    td = MagicMock()
    bridge = TelegramCallBridge(td, system_instruction="Be Aya", history=False)
    with (
        patch.dict(sys.modules, {"ntgcalls": fake_ntgcalls}),
        patch("aya.telegram.call_bridge.LiveCallSession", FakeLive),
    ):
        bridge.start_call_media(
            {
                "id": 77,
                "user_id": 55,
                "is_outgoing": False,
                "state": {"protocol": {"library_versions": ["8.0.0"]}},
            }
        )
        ntg_inst = bridge._ntg
        assert len(stream_configs) == 2
        cap_mode, cap_desc = stream_configs[0]
        play_mode, play_desc = stream_configs[1]
        assert cap_mode == "CAPTURE"
        assert cap_desc.microphone.sample_rate == 24000
        assert play_mode == "PLAYBACK"
        # Critical: PLAYBACK must configure microphone (not speaker) so ntgcalls enables incoming audio.
        assert play_desc.microphone is not None
        assert play_desc.microphone.sample_rate == 16000
        assert play_desc.speaker is None

        # Simulate WebRTC connection becoming CONNECTED, then push caller frames.
        ntg_inst.conn_cb(55, types.SimpleNamespace(kind="NORMAL", state="ConnectionState.CONNECTED"))
        for _ in range(8):
            ntg_inst.frames_cb(55, "PLAYBACK", 0, [FakeFrame(b"\x10\x20" * 160)])
        import time

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (not sent_audio or not sent_texts or not any(d != b"\x00" * 480 for _, _, d in sent_frames)):
            time.sleep(0.02)
        bridge.stop_call(77)

    assert len(sent_texts) == 1
    assert any(mime == "audio/pcm;rate=16000" and len(b) >= 1920 for b, mime in sent_audio)
    assert any(uid == 55 and len(data) == 480 and data != b"\x00" * 480 for uid, _, data in sent_frames)


def _fake_ntgcalls_module(stream_configs, sent_frames):
    import types

    class FakeAudioDesc:
        def __init__(self, source, sample_rate, channels, inp, keep_open):
            self.media_source = source
            self.sample_rate = sample_rate
            self.channel_count = channels

    class FakeMediaDesc:
        def __init__(self, microphone=None, speaker=None, camera=None, screen=None):
            self.microphone = microphone
            self.speaker = speaker

    class FakeNTG:
        def __init__(self):
            self.frames_cb = None
            self.conn_cb = None

        @staticmethod
        def get_protocol():
            return types.SimpleNamespace(library_versions=["8.0.0"])

        def on_signaling_data(self, cb):
            pass

        def on_frames(self, cb):
            self.frames_cb = cb

        def on_connection_change(self, cb):
            self.conn_cb = cb

        async def create_p2p_call(self, uid):
            pass

        async def set_stream_sources(self, uid, mode, desc):
            stream_configs.append((mode, desc))

        async def skip_exchange(self, uid, key, outgoing):
            pass

        async def connect_p2p(self, uid, servers, versions, p2p_allowed, params):
            pass

        async def send_external_frame(self, uid, dev, data, frame_data):
            sent_frames.append((uid, dev, data))

        async def stop(self, uid):
            pass

    return types.SimpleNamespace(
        NTgCalls=FakeNTG,
        StreamMode=types.SimpleNamespace(CAPTURE="CAPTURE", PLAYBACK="PLAYBACK"),
        StreamDevice=types.SimpleNamespace(MICROPHONE=0, SPEAKER=1),
        MediaSource=types.SimpleNamespace(EXTERNAL="EXTERNAL"),
        AudioDescription=FakeAudioDesc,
        MediaDescription=FakeMediaDesc,
        FrameData=lambda: object(),
        RTCServer=lambda *a: a,
    )


def test_live_call_session_declares_tools() -> None:
    session = LiveCallSession(
        _settings(),
        system_instruction="Be Aya",
        tools=[{"functionDeclarations": [{"name": "end_call"}]}],
    )
    setup = session._setup_payload("gemini-4-live")["setup"]
    assert setup["tools"][0]["functionDeclarations"][0]["name"] == "end_call"
    assert setup["systemInstruction"]["parts"][0]["text"] == "Be Aya"

    plain = LiveCallSession(_settings())._setup_payload("gemini-4-live")["setup"]
    assert "tools" not in plain
    assert "tools" not in session._setup_payload("gemini-4-live", include_tools=False)["setup"]


def test_live_call_retries_without_tools_when_setup_rejects_them() -> None:
    """A router that rejects `tools` must not lose the call entirely."""
    payloads: list[dict] = []

    class FakeWS:
        def __init__(self, index: int) -> None:
            self.index = index

        async def send(self, data: str) -> None:
            payloads.append(json.loads(data))

        async def recv(self) -> str:
            if "tools" in payloads[-1]["setup"]:
                return json.dumps({"error": "tools are not supported"})
            return json.dumps({"setupComplete": {}})

        async def close(self) -> None:
            return None

    class FakeWebsockets:
        def __init__(self) -> None:
            self.count = 0

        async def connect(self, url, **kwargs):
            self.count += 1
            return FakeWS(self.count)

    fake = FakeWebsockets()
    session = LiveCallSession(
        _settings(),
        system_instruction="Be Aya",
        tools=[{"functionDeclarations": [{"name": "end_call"}]}],
    )
    import sys

    with patch.dict(sys.modules, {"websockets": fake}):
        model = asyncio.run(session.connect())

    assert model == "gemini-4-live"
    assert session._tools_rejected is True
    assert "tools" in payloads[0]["setup"]
    assert "tools" not in payloads[-1]["setup"]


def test_call_history_records_turns_and_duration(tmp_path: Path) -> None:
    from aya.telegram.call_history import CallHistoryStore

    store = CallHistoryStore(tmp_path / "calls.json")
    store.start(11, 5, name="Friend", is_outgoing=True, started_at=1000.0)
    store.append_turn(11, "user", "привіт", at=1002.0)
    store.append_turn(11, "aya", "привіт, як ти?", at=1003.0)
    assert len(store.active()) == 1

    row = store.finish(11, reason="aya_hangup", ended_at=1060.0)
    assert row is not None
    assert row["duration"] == 60.0
    assert row["direction"] == "out"
    assert [turn["role"] for turn in row["turns"]] == ["user", "aya"]
    assert store.active() == []

    # A fresh instance reads the same file, so history survives restarts.
    reloaded = CallHistoryStore(tmp_path / "calls.json").get(11)
    assert reloaded is not None
    assert reloaded["turns"][1]["text"] == "привіт, як ти?"


def test_call_bridge_hangup_discards_and_saves_transcript(tmp_path: Path, monkeypatch) -> None:
    import time as _time

    from aya.telegram.call_bridge import TelegramCallBridge
    from aya.telegram.call_history import CallHistoryStore

    monkeypatch.setattr(
        "aya.telegram.call_bridge._contact_name", lambda user_id: "Friend"
    )
    recorded: list[dict] = []
    monkeypatch.setattr(
        "aya.telegram.call_bridge._diary_engine_if_ready", lambda: None
    )

    class FakeChatStore:
        def record_message(self, *args, **kwargs):
            recorded.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr(
        "aya.telegram.chat_store.get_default_chat_store", lambda: FakeChatStore()
    )

    td = MagicMock()
    history = CallHistoryStore(tmp_path / "calls.json")
    bridge = TelegramCallBridge(td, system_instruction="Be Aya", history=history)

    class FakeLive:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.sent: list[str] = []

        async def connect(self):
            return "gemini-4-live"

        async def send_turns(self, turns, turn_complete=False):
            pass

        async def send_text(self, text, end_of_turn=True):
            self.sent.append(text)

        async def send_tool_response(self, responses):
            pass

        async def send_audio(self, data, mime_type="audio/pcm;rate=16000"):
            pass

        async def receive(self):
            await asyncio.sleep(5)

        async def close(self):
            pass

    stream_configs: list[tuple[str, Any]] = []
    sent_frames: list[tuple[int, int, bytes]] = []
    import sys

    with (
        patch.dict(sys.modules, {"ntgcalls": _fake_ntgcalls_module(stream_configs, sent_frames)}),
        patch("aya.telegram.call_bridge.LiveCallSession", FakeLive),
    ):
        bridge.start_call_media(
            {
                "id": 91,
                "user_id": 55,
                "is_outgoing": True,
                "state": {"protocol": {"library_versions": ["8.0.0"]}},
            }
        )
        info = bridge._calls[91]
        assert info["live"].kwargs["tools"], "live session must receive call tools"
        bridge._record_turn(info, "user", "привіт", final=True)
        bridge._record_turn(info, "aya", "привіт, як справи?", final=True)
        assert bridge.call_id_for_user(55) == 91
        assert [call["call_id"] for call in bridge.active_calls()] == [91]

        assert bridge.hangup(91, reason="aya_hangup") is True
        deadline = _time.monotonic() + 3.0
        while _time.monotonic() < deadline and not (
            history.get(91) or {}
        ).get("ended_at"):
            _time.sleep(0.02)

    td.discard_call.assert_called_once()
    row = history.get(91)
    assert row is not None
    assert row["reason"] == "aya_hangup"
    assert [turn["role"] for turn in row["turns"]] == ["user", "aya"]
    assert any("voice call" in str(item["args"][3]) for item in recorded)
    assert bridge.active_calls() == []


def test_call_bridge_end_call_tool_hangs_up(tmp_path: Path) -> None:
    from aya.telegram.call_bridge import TelegramCallBridge
    from aya.telegram.call_history import CallHistoryStore

    td = MagicMock()
    bridge = TelegramCallBridge(
        td, history=CallHistoryStore(tmp_path / "calls.json")
    )
    hung_up: list[tuple[int, str]] = []
    bridge.hangup = lambda call_id, reason="": (  # type: ignore[method-assign]
        hung_up.append((call_id, reason)),
        True,
    )[1]

    class FakeLive:
        def __init__(self) -> None:
            self.said: list[str] = []

        async def send_text(self, text, end_of_turn=True):
            self.said.append(text)

    info = {"call_id": 12, "user_id": 5, "live": FakeLive()}

    async def _run() -> None:
        result = await bridge._run_live_tool(info, "end_call", {"reason": "bye"})
        assert result["ended"] is True

    asyncio.run(_run())
    assert info["live"].said, "Aya says a farewell before hanging up"
    assert hung_up and hung_up[0][1] == "bye"


def test_call_bridge_place_call_starts_outgoing_call(tmp_path: Path, monkeypatch) -> None:
    from aya.telegram.call_bridge import TelegramCallBridge
    from aya.telegram.call_history import CallHistoryStore

    monkeypatch.setattr(
        "aya.telegram.call_bridge._resolve_call_target", lambda target: (77, "")
    )
    monkeypatch.setattr(
        "aya.telegram.call_bridge._contact_name", lambda user_id: "Friend"
    )
    td = MagicMock()
    td.create_call.return_value = {"id": 555}
    history = CallHistoryStore(tmp_path / "calls.json")
    bridge = TelegramCallBridge(td, history=history)

    call = bridge.place_call("@friend")
    assert call["id"] == 555
    td.create_call.assert_called_once_with(77, is_video=False)
    assert history.get(555)["direction"] == "out"


def test_voice_routes_not_shadowed_by_fallback() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from aya.api.routes import fallback, voice

    app = FastAPI()
    voice.register(app)
    fallback.register(app)
    client = TestClient(app)
    resp = client.get("/v1/voice/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["live_model"] == "gemini-4-live"
    assert data["transcribe_model"] == "gemini-3.5-transcribe"


def test_transcript_deltas_merge_into_one_turn(tmp_path: Path) -> None:
    """Regression: Gemini Live streams transcription as deltas.

    Each delta used to become its own turn, which flooded the chat store with
    fragments ("Привіт! Я вже" / "на зв'язку.") and evicted the real
    conversation (67 of 100 messages in one real chat).
    """
    from aya.telegram.call_bridge import TelegramCallBridge
    from aya.telegram.call_history import CallHistoryStore

    history = CallHistoryStore(tmp_path / "calls.json")
    bridge = TelegramCallBridge(MagicMock(), history=history)
    info = {"call_id": 5, "user_id": 7, "transcript": []}
    history.start(5, 7)

    # Three deltas of one sentence, then a turn boundary.
    bridge._record_turn(info, "aya", "Привіт! Я вже")
    bridge._record_turn(info, "aya", " на зв'язку.")
    bridge._record_turn(info, "aya", " Що в нас сьогодні?")
    assert info["transcript"] == [], "nothing is stored until the turn closes"

    bridge._record_turn(info, "aya", "", final=True)
    assert [t["text"] for t in info["transcript"]] == [
        "Привіт! Я вже на зв'язку. Що в нас сьогодні?"
    ]

    # A speaker change closes the previous turn automatically.
    bridge._record_turn(info, "user", "Алло.")
    bridge._record_turn(info, "aya", "Чую тебе.")
    bridge._flush_turn(info)
    roles = [t["role"] for t in info["transcript"]]
    assert roles == ["aya", "user", "aya"]
    assert info["transcript"][1]["text"] == "Алло."


def test_call_mirrors_one_message_into_chat_not_one_per_turn(
    tmp_path: Path, monkeypatch
) -> None:
    """A call must leave one recap message, not dozens of fragments."""
    from aya.telegram.call_bridge import TelegramCallBridge
    from aya.telegram.call_history import CallHistoryStore

    recorded: list[str] = []

    class FakeChatStore:
        def record_message(self, chat_id, name, direction, text, **kwargs):
            recorded.append(text)

    monkeypatch.setattr(
        "aya.telegram.chat_store.get_default_chat_store", lambda: FakeChatStore()
    )
    monkeypatch.setattr(
        "aya.telegram.call_bridge._diary_engine_if_ready", lambda: None
    )
    monkeypatch.setattr(
        "aya.telegram.call_bridge._contact_name", lambda uid: "Friend"
    )

    bridge = TelegramCallBridge(
        MagicMock(), history=CallHistoryStore(tmp_path / "calls.json")
    )
    info = {
        "call_id": 9,
        "user_id": 7,
        "started_at": 1000.0,
        "is_outgoing": True,
        "transcript": [
            {"role": "user", "text": "привіт", "at": 1001.0},
            {"role": "aya", "text": "привіт, як справи?", "at": 1002.0},
            {"role": "user", "text": "добре", "at": 1003.0},
        ],
    }
    bridge._finalize_call(info, reason="ended", ended_at=1060.0)

    assert len(recorded) == 1, f"expected one recap, got {len(recorded)}"
    assert recorded[0].startswith("[voice call 1m 0s, you called]")
    assert "привіт" in recorded[0]
