"""
Aya Configuration System
Hot-reloadable TOML configuration with change detection.
"""

import os
import time
import threading
import tomllib
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional, Dict, Any
import logging

logger = logging.getLogger("aya.config")


@dataclass
class LLMConfig:
    provider: str = "lmstudio"
    endpoint: str = "http://localhost:1234/v1"
    model: str = "google/gemma-4-e2b"
    api_key: str = "lm-studio"
    temperature: float = 0.7
    max_tokens: int = 4096
    top_p: float = 0.95
    frequency_penalty: float = 0.1
    presence_penalty: float = 0.1


@dataclass
class EmbeddingConfig:
    provider: str = "lmstudio"
    endpoint: str = "http://localhost:1234/v1"
    model: str = "nomic-embed-text-v1.5"
    api_key: str = "lm-studio"


@dataclass
class DiaryConfig:
    trigger_tokens: int = 40000
    embedding_dim: int = 768
    save_path: str = "data/diary"
    max_relevant_entries: int = 5
    max_file_size_kb: int = 500


@dataclass
class WorkingMemoryConfig:
    save_path: str = "data/working_memory.md"


@dataclass
class AntiRepeatConfig:
    enabled: bool = True
    trigger_max: float = 0.95
    trigger_avg: float = 0.85
    max_consecutive_repeats: int = 3


@dataclass
class TypoConfig:
    enabled: bool = True
    probability: float = 0.02


@dataclass
class ProactiveConfig:
    enabled: bool = True
    interval_minutes: int = 27
    skip_chance: float = 0.5

@dataclass
class ProactiveInitiativeConfig:
    enabled: bool = True
    interval_seconds: int = 30
    skip_chance: float = 0.2
    respect_sleep: bool = True
    news_topic: str = "the latest AI and technology news"


@dataclass
class RandomSleepConfig:
    enabled: bool = True
    sleep_chance: float = 0.01
    min_minutes: int = 15
    max_minutes: int = 120


@dataclass
class TypingDelayConfig:
    enabled: bool = True
    words_per_minute: int = 130
    base_delay_ms: int = 500


@dataclass
class ToolReminderConfig:
    enabled: bool = True
    probability: float = 0.02


@dataclass
class MessageSplittingConfig:
    enabled: bool = True
    max_messages: int = 5
    max_chars_per_message: int = 200


@dataclass
class KnownPerson:
    """A person Aya knows. hazyain is the owner; others (e.g. li) are friends/contacts."""
    name: str = ""
    nickname: str = ""
    role: str = "friend"  # owner | friend | contact

@dataclass
class PeopleConfig:
    """People in Aya's life, indexed by key (hazyain, li, ...)."""
    known: Dict[str, KnownPerson] = field(default_factory=dict)

    @property
    def owner(self) -> Optional[KnownPerson]:
        for person in self.known.values():
            if person.role == "owner":
                return person
        return None

    def describe(self) -> str:
        lines = [f"- {v.name} (@{v.nickname}), role: {v.role}" for v in self.known.values()]
        return "\n".join(lines) if lines else "(none)"

@dataclass
class CapabilitiesConfig:
    """Feature toggles mirroring kuni's capability flags."""
    take_photo: bool = False
    record_voice: bool = False
    vision: bool = False
    hearing: bool = False
    use_stickers: bool = False
    web_search: bool = False
    react: bool = True
    forward: bool = True
    edit: bool = True
    delete: bool = True

@dataclass
class VisionConfig:
    provider: str = "lmstudio"
    endpoint: str = "http://localhost:1234/v1"
    model: str = "local-vision-model"
    api_key: str = "lm-studio"

@dataclass
class TTSConfig:
    provider: str = "none"
    endpoint: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini-tts"
    voice: str = "nova"
    api_key: str = ""

@dataclass
class ImageConfig:
    """Stable Diffusion (AUTOMATIC1111) backend for #take_photo."""
    enabled: bool = False
    endpoint: str = "http://localhost:7860"
    save_path: str = "data/gallery"

@dataclass
class DebounceConfig:
    """Wait before sending to the LLM so rapid multi-message bursts are combined into one turn."""
    enabled: bool = True
    seconds: float = 3.0

@dataclass
class WebSearchConfig:
    enabled: bool = False
    provider: str = "duckduckgo"
    endpoint: str = "http://localhost:1234/v1"
    model: str = "local-model"
    api_key: str = "lm-studio"

@dataclass
class TelegramConfig:
    enabled: bool = True
    bot_token: str = ""
    owner_chat_id: str = ""
    lockdown: str = "OWNER_ONLY"
    allowed_users: Dict[str, str] = field(default_factory=dict)


@dataclass
class FallbackProvider:
    enabled: bool = False
    endpoint: str = ""
    model: str = ""
    api_key: str = ""


@dataclass
class Config:
    character_name: str = "Aya"
    character_nickname: str = "aya"
    hazyain_name: str = "superstilist"
    hazyain_nickname: str = "hazyain"
    language: str = "en"

    llm: LLMConfig = field(default_factory=LLMConfig)
    llm_embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    fallback_providers: Dict[str, FallbackProvider] = field(default_factory=dict)

    diary: DiaryConfig = field(default_factory=DiaryConfig)
    working_memory: WorkingMemoryConfig = field(default_factory=WorkingMemoryConfig)
    anti_repeat: AntiRepeatConfig = field(default_factory=AntiRepeatConfig)
    typo_simulation: TypoConfig = field(default_factory=TypoConfig)
    proactive: ProactiveConfig = field(default_factory=ProactiveConfig)
    proactive_initiative: ProactiveInitiativeConfig = field(default_factory=ProactiveInitiativeConfig)
    random_sleep: RandomSleepConfig = field(default_factory=RandomSleepConfig)
    typing_delay: TypingDelayConfig = field(default_factory=TypingDelayConfig)
    tool_reminder: ToolReminderConfig = field(default_factory=ToolReminderConfig)
    message_splitting: MessageSplittingConfig = field(default_factory=MessageSplittingConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)

    people: PeopleConfig = field(default_factory=PeopleConfig)
    capabilities: CapabilitiesConfig = field(default_factory=CapabilitiesConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    tts: TTSConfig = field(default_factory=TTSConfig)
    image: ImageConfig = field(default_factory=ImageConfig)
    web_search: WebSearchConfig = field(default_factory=WebSearchConfig)

    debounce: DebounceConfig = field(default_factory=DebounceConfig)

    log_level: str = "INFO"
    log_file: str = "data/aya.log"


class ConfigManager:
    def __init__(self, config_path: str = "config.toml"):
        self.config_path = Path(config_path)
        self._config = Config()
        self._last_mtime = 0.0
        self._callbacks: list = []
        self._lock = threading.Lock()
        self.load()

    @property
    def config(self) -> Config:
        return self._config

    def load(self) -> Config:
        try:
            if not self.config_path.exists():
                return self._config

            with open(self.config_path, "rb") as f:
                raw = tomllib.load(f)

            self._apply_raw(raw)
            self._last_mtime = self.config_path.stat().st_mtime
            return self._config

        except Exception as e:
            logger.error(f"Failed to load config: {e}")
            return self._config

    def _apply_raw(self, raw: Dict[str, Any]):
        general = raw.get("general", {})
        self._config.character_name = general.get("character_name", self._config.character_name)
        self._config.character_nickname = general.get("character_nickname", self._config.character_nickname)
        self._config.hazyain_name = general.get("hazyain_name", self._config.hazyain_name)
        self._config.hazyain_nickname = general.get("hazyain_nickname", self._config.hazyain_nickname)
        self._config.language = general.get("language", self._config.language)

        llm = raw.get("llm", {})
        self._config.llm = LLMConfig(**{k: llm.get(k, v) for k, v in self._config.llm.__dict__.items()})

        embedding = raw.get("llm_embedding", {})
        self._config.llm_embedding = EmbeddingConfig(**{k: embedding.get(k, v) for k, v in self._config.llm_embedding.__dict__.items()})

        diary = raw.get("diary", {})
        self._config.diary = DiaryConfig(**{k: diary.get(k, v) for k, v in self._config.diary.__dict__.items()})

        wm = raw.get("working_memory", {})
        self._config.working_memory = WorkingMemoryConfig(**{k: wm.get(k, v) for k, v in self._config.working_memory.__dict__.items()})

        ar = raw.get("anti_repeat", {})
        self._config.anti_repeat = AntiRepeatConfig(**{k: ar.get(k, v) for k, v in self._config.anti_repeat.__dict__.items()})

        ts = raw.get("typo_simulation", {})
        self._config.typo_simulation = TypoConfig(**{k: ts.get(k, v) for k, v in self._config.typo_simulation.__dict__.items()})

        pr = raw.get("proactive", {})
        self._config.proactive = ProactiveConfig(**{k: pr.get(k, v) for k, v in self._config.proactive.__dict__.items()})
        pi = raw.get("proactive_initiative", {})
        self._config.proactive_initiative = ProactiveInitiativeConfig(**{k: pi.get(k, v) for k, v in self._config.proactive_initiative.__dict__.items()})

        rs = raw.get("random_sleep", {})
        self._config.random_sleep = RandomSleepConfig(**{k: rs.get(k, v) for k, v in self._config.random_sleep.__dict__.items()})

        td = raw.get("typing_delay", {})
        self._config.typing_delay = TypingDelayConfig(**{k: td.get(k, v) for k, v in self._config.typing_delay.__dict__.items()})

        tr = raw.get("tool_reminder", {})
        self._config.tool_reminder = ToolReminderConfig(**{k: tr.get(k, v) for k, v in self._config.tool_reminder.__dict__.items()})

        ms = raw.get("message_splitting", {})
        self._config.message_splitting = MessageSplittingConfig(**{k: ms.get(k, v) for k, v in self._config.message_splitting.__dict__.items()})

        tg = raw.get("telegram", {})
        allowed = tg.get("allowed_users", {})
        self._config.telegram = TelegramConfig(
            enabled=tg.get("enabled", True),
            bot_token=tg.get("bot_token", ""),
            owner_chat_id=tg.get("owner_chat_id", ""),
            lockdown=tg.get("lockdown", "OWNER_ONLY"),
            allowed_users={str(k): str(v) for k, v in allowed.items()} if isinstance(allowed, dict) else {},
        )

        pe = raw.get("people", {})
        people = PeopleConfig()
        for key, values in pe.items():
            if isinstance(values, dict):
                people.known[key] = KnownPerson(
                    name=values.get("name", key),
                    nickname=values.get("nickname", key),
                    role=values.get("role", "friend"),
                )
        self._config.people = people

        cap = raw.get("capabilities", {})
        self._config.capabilities = CapabilitiesConfig(
            **{k: cap.get(k, v) for k, v in self._config.capabilities.__dict__.items()}
        )

        vis = raw.get("vision", {})
        self._config.vision = VisionConfig(
            **{k: vis.get(k, v) for k, v in self._config.vision.__dict__.items()}
        )

        tts = raw.get("tts", {})
        self._config.tts = TTSConfig(
            **{k: tts.get(k, v) for k, v in self._config.tts.__dict__.items()}
        )

        img = raw.get("image", {})
        self._config.image = ImageConfig(
            **{k: img.get(k, v) for k, v in self._config.image.__dict__.items()}
        )

        db = raw.get("debounce", {})
        self._config.debounce = DebounceConfig(
            **{k: db.get(k, v) for k, v in self._config.debounce.__dict__.items()}
        )

        ws = raw.get("web_search", {})
        self._config.web_search = WebSearchConfig(
            **{k: ws.get(k, v) for k, v in self._config.web_search.__dict__.items()}
        )

        fb = raw.get("fallback_providers", {})
        for name, values in fb.items():
            if isinstance(values, dict):
                self._config.fallback_providers[name] = FallbackProvider(**values)

        log = raw.get("logging", {})
        self._config.log_level = log.get("level", "INFO")
        self._config.log_file = log.get("file", "data/aya.log")

    def check_for_changes(self) -> bool:
        try:
            if not self.config_path.exists():
                return False
            current_mtime = self.config_path.stat().st_mtime
            if current_mtime > self._last_mtime:
                return True
        except OSError:
            pass
        return False

    def hot_reload(self) -> bool:
        if self.check_for_changes():
            with self._lock:
                if self.check_for_changes():
                    self.load()
                    for callback in self._callbacks:
                        try:
                            callback(self._config)
                        except Exception as e:
                            logger.error(f"Config callback error: {e}")
                    return True
        return False

    def on_change(self, callback):
        self._callbacks.append(callback)


_config_manager: Optional[ConfigManager] = None


def get_config() -> Config:
    global _config_manager
    if _config_manager is None:
        _config_manager = ConfigManager()
    return _config_manager.config


def get_config_manager() -> ConfigManager:
    global _config_manager
    if _config_manager is None:
        _config_manager = ConfigManager()
    return _config_manager
