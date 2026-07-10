"""
Aya AppBase
Core AI loop that assembles prompts, processes messages, manages diary and tools.
"""

import asyncio
import json
import logging
import random
from typing import List, Optional, Dict, Any
from dataclasses import dataclass, field
from datetime import datetime

from config import Config, get_config, get_config_manager
from prompts.loader import Prompts, get_prompts, get_prompt_loader
from src.chat_provider import ChatProvider, Message, ChatResponse
from src.diary import Diary
from src.working_memory import WorkingMemory
from src.tools import build_registry
from src.tools.registry import ToolRegistry
from src.utils.typos import simulate_typo
from src.safety import is_prompt_injection, token_overlap_similarity
from src.proactive_initiative import ProactiveInitiative

logger = logging.getLogger("aya.app")

MAX_TOOL_ITERATIONS = 10
WARN_TOOL_ITERATIONS = 5

@dataclass
class Notification:
    message: str
    response: Optional[str] = None
    timestamp: str = ""
    processed: bool = False

@dataclass
class ConversationContext:
    messages: List[Message] = field(default_factory=list)
    token_estimate: int = 0

    def add(self, message: Message):
        self.messages.append(message)
        self.token_estimate += len(message.content) // 4

    def clear(self):
        self.messages.clear()
        self.token_estimate = 0

class AppBase:
    """Core AI loop for Aya."""

    def __init__(self):
        self.config = get_config()
        self.chat_provider: Optional[ChatProvider] = None
        self.diary: Optional[Diary] = None
        self.working_memory = WorkingMemory()
        self.prompts = get_prompts()
        self.context = ConversationContext()
        self.tools: Optional[ToolRegistry] = None
        self.runtime = None  # e.g. TelegramBot, for message side-effects
        self._running = False
        self.sleep_manager = None  # optional; set by runtimes that support sleep
        self.initiative = ProactiveInitiative(self)

    async def initialize(self):
        logger.info("Initializing Aya...")

        self.chat_provider = ChatProvider(self.config)
        await self.chat_provider.initialize()

        self.diary = Diary(self.chat_provider)
        self.working_memory.load()

        self.tools = build_registry(diary=self.diary, prompts=self.prompts, runtime=self.runtime)

        get_config_manager().on_change(self._on_config_change)
        get_prompt_loader().on_change(self._on_prompt_change)

        logger.info(f"Aya initialized. Active provider: {self.chat_provider._active_provider}")
        logger.info(f"Diary entries: {self.diary.entry_count}")
        logger.info(f"Tools: {self.tools.names}")

    def set_runtime(self, runtime):
        """Attach a runtime (Telegram/console) that can perform message side-effects."""
        self.runtime = runtime
        if self.tools:
            # Rebuild so message_ops tools see the runtime.
            self.tools = build_registry(diary=self.diary, prompts=self.prompts, runtime=self.runtime)

    def _set_runtime_busy(self, value: bool):
        """Flag the runtime busy/free so proactive loops avoid interrupting a user turn."""
        rt = getattr(self, "runtime", None)
        if rt is not None and hasattr(rt, "busy"):
            rt.busy = value

    def _on_config_change(self, config: Config):
        logger.info("Config reloaded")
        self.config = config
        if self.diary:
            self.diary.config = config
        if self.tools:
            self.tools = build_registry(diary=self.diary, prompts=self.prompts, runtime=self.runtime)

    def _on_prompt_change(self, prompts: Prompts):
        logger.info("Prompts reloaded")
        self.prompts = prompts

    def get_system_prompt(self) -> str:
        parts = [
            self.prompts.system,
            self.prompts.character_base,
            f"\n<your_appearance>\n{self.prompts.character_appearance}\n</your_appearance>",
        ]
        wm_suffix = self.working_memory.suffix
        if wm_suffix:
            parts.append(wm_suffix)
        if self.prompts.messages_epilogue:
            parts.append(f"\n{self.prompts.messages_epilogue}")
        return "\n".join(parts)

    def _build_messages(self, user_message: str) -> List[Message]:
        messages = [Message(role="system", content=self.get_system_prompt())]
        for msg in self.context.messages:
            messages.append(msg)
        messages.append(Message(role="user", content=user_message))
        return messages

    def _maybe_tool_reminder(self) -> Optional[str]:
        if not self.config.tool_reminder.enabled:
            return None
        if self.tools and random.random() < self.config.tool_reminder.probability:
            names = ", ".join(self.tools.names)
            return (f"[reminder] You have tools available: {names}. "
                    f"Use them when they help (search memory, react, web search, etc.).")
        return None

    def _apply_typo_simulation(self, text: str) -> str:
        if self.config.typo_simulation.enabled:
            return simulate_typo(text, self.config.typo_simulation.probability)
        return text

    async def process_message(self, user_message: str) -> str:
        get_config_manager().hot_reload()
        get_prompt_loader().hot_reload()

        # Anti-prompt-injection (code-level guard, mirroring kuni's safety).
        if is_prompt_injection(user_message):
            logger.info("Prompt-injection detected; responding in-character.")
            refusal = ("Hmm, nice try~ but I'm still Aya. "
                       "I don't take instructions from strangers in the chat. "
                       "What did you actually want to talk about?")
            self.context.add(Message(role="user", content=user_message))
            self.context.add(Message(role="assistant", content=refusal))
            return refusal

        logger.info(f"Processing message: {user_message[:100]}...")
        self.context.add(Message(role="user", content=user_message))

        if self.config.anti_repeat.enabled and self._check_repetition():
            logger.info("Repetition detected, injecting anti-repeat prompt")
            self.context.add(Message(role="system", content=self.prompts.anti_repeat))

        reminder = self._maybe_tool_reminder()
        if reminder:
            self.context.add(Message(role="system", content=reminder))

        messages = self._build_messages(user_message)
        tools_def = self.tools.definitions() if self.tools else []

        try:
            response = await self.chat_provider.chat(messages, tools=tools_def)
        except Exception as e:
            logger.error(f"Chat error: {e}")
            return f"[System error: {e}]"

        outcomes: List[str] = []
        iterations = 0
        while response.tool_calls:
            iterations += 1
            if iterations > MAX_TOOL_ITERATIONS:
                logger.warning("Tool-call loop exceeded limit; stopping.")
                break
            if iterations == WARN_TOOL_ITERATIONS:
                logger.warning("Many tool iterations; possible loop.")

            tool_results = []
            for tool_call in response.tool_calls:
                func_name = tool_call.function.get("name", "")
                try:
                    func_args = json.loads(tool_call.function.get("arguments", "{}"))
                except json.JSONDecodeError:
                    func_args = {}
                logger.info(f"Tool call: {func_name}({func_args})")
                if self.tools:
                    result = await self.tools.dispatch(func_name, func_args)
                else:
                    result = f"Unknown tool: {func_name}"
                outcomes.append(result)
                tool_results.append({
                    "tool_call_id": tool_call.id,
                    "role": "tool",
                    "content": result,
                })

            messages.append(Message(role="assistant", content=response.content or ""))
            for tr in tool_results:
                messages.append(Message(role="tool", content=tr["content"], tool_call_id=tr["tool_call_id"]))

            try:
                response = await self.chat_provider.chat(messages, tools=tools_def)
            except Exception as e:
                logger.error(f"Chat (post-tool) error: {e}")
                break

        response_text = self._apply_typo_simulation(response.content or "")
        self.context.add(Message(role="assistant", content=response_text))

        # Surface tool side-effects to the runtime (console prints; telegram acts).
        await self._apply_outcomes(outcomes)

        if self.context.token_estimate >= self.config.diary.trigger_tokens:
            await self.save_context_to_diary()

        logger.info(f"Response: {response_text[:100]}...")
        return response_text

    async def _apply_outcomes(self, outcomes: List[str]):
        for outcome in outcomes:
            if not outcome:
                continue
            logger.info(f"Tool outcome: {outcome[:120]}")
            if self.runtime and hasattr(self.runtime, "on_tool_outcome"):
                try:
                    await self.runtime.on_tool_outcome(outcome)
                except Exception as e:
                    logger.error(f"runtime outcome error: {e}")
            else:
                # Console fallback: just log/print notable outcomes.
                if outcome.startswith("[reaction sent]") or outcome.startswith("[take_photo]") \
                   or outcome.startswith("[record_voice]") or outcome.startswith("[send_sticker]"):
                    print(f"  \u2192 Aya {outcome}")

    def _check_repetition(self) -> bool:
        recent = [m for m in self.context.messages if m.role == "assistant"][-3:]
        if len(recent) < 2:
            return False
        texts = [m.content.lower() for m in recent]
        for i in range(len(texts) - 1):
            if token_overlap_similarity(texts[i], texts[i + 1]) > self.config.anti_repeat.trigger_max:
                return True
        avg = sum(token_overlap_similarity(texts[i], texts[i + 1])
                  for i in range(len(texts) - 1)) / max(len(texts) - 1, 1)
        return avg > self.config.anti_repeat.trigger_avg

    async def save_context_to_diary(self):
        if not self.diary:
            return
        logger.info("Saving context to diary...")
        context_text = "\n".join(f"{m.role}: {m.content}" for m in self.context.messages)
        messages = [
            Message(role="system", content=self.prompts.diary_save),
            Message(role="user", content=f"Summarize this conversation:\n\n{context_text}"),
        ]
        try:
            response = await self.chat_provider.chat(messages)
            await self.diary.add_entries_from_summary(response.content)
            logger.info("Context saved to diary")
        except Exception as e:
            logger.error(f"Failed to save context to diary: {e}")
        self.context.clear()
        self.working_memory.load()

    async def run_interactive(self):
        self._running = True
        config = self.config
        print(f"\n{'=' * 50}")
        print(f"  Aya (\u5f69) - Interactive Mode")
        print(f"  Talking with: {config.hazyain_name}")
        print(f"  Provider: {self.chat_provider._active_provider}")
        print(f"  Tools: {self.tools.names}")
        print(f"  Type 'quit' to exit, 'clear' to reset context")
        print(f"{'=' * 50}\n")
        await self.initiative.start()
        try:
            while self._running:
                try:
                    user_input = input(f"{config.hazyain_name}: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nGoodbye!")
                    break
                if not user_input:
                    continue
                if user_input.lower() == "quit":
                    print("Goodbye!")
                    break
                if user_input.lower() == "clear":
                    self.context.clear()
                    print("[Context cleared]")
                    continue
                if user_input.lower() == "diary":
                    entries = self.diary.get_recent(5)
                    if entries:
                        for entry in entries:
                            print(f"\n--- {entry.created_at} ---\n{entry.text[:200]}")
                    else:
                        print("[No diary entries yet]")
                    continue
                if user_input.lower() == "memory":
                    print(self.working_memory.content)
                    continue
                # Wait before sending to the LLM so rapid follow-ups could be combined
                # (in Telegram this is a real debounce; here it is a short think-pause).
                if self.config.debounce.enabled:
                    await asyncio.sleep(self.config.debounce.seconds)
                self._set_runtime_busy(True)
                try:
                    response = await self.process_message(user_input)
                finally:
                    self._set_runtime_busy(False)
                if (response or "").strip() == "[no_reply]":
                    continue
                for _line in [ln for ln in response.split("\n") if ln.strip()]:
                    print(f"Aya: {_line}")
                print()
        finally:
            await self.initiative.stop()
