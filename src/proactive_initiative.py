"""
Aya Proactive Initiative
A short-cycle autonomy loop, separate from the slow [proactive] reflection.

Every `interval_seconds` Aya is asked "what do you want to do?" and shown a
menu of candidate plans (the "guesses"). She picks ONE manually; the chosen
plan's steps are then executed:

  - write_diary      : reflect and save a memory to her diary
  - write_to_user    : send a short, warm message to her owner out of the blue
  - read_dialog      : re-read recent conversations + diary and quietly reflect
  - read_news        : look at the news (web_search) and remember what she saw
  - multi-step plans : read news -> write diary -> write to user, etc.
"""

import asyncio
import json
import logging
import random
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from config import get_config

logger = logging.getLogger("aya.proactive_initiative")


@dataclass
class Plan:
    """A candidate action the AI can choose from the menu."""
    id: str
    label: str
    description: str
    steps: List[str] = field(default_factory=list)


# The default menu of "guesses". `steps` are action names run in order.
DEFAULT_PLANS: List[Plan] = [
    Plan("diary", "Write a diary entry",
         "Reflect on what happened and save a memory to your diary.",
         ["write_diary"]),
    Plan("message", "Write to your owner",
         "Send a short, warm message to hazyain out of the blue.",
         ["write_to_user"]),
    Plan("read", "Read all dialog",
         "Re-read your recent conversations and diary, and quietly reflect.",
         ["read_dialog"]),
    Plan("news_diary", "Read news then write diary",
         "Look at the news, then record what you learned in your diary.",
         ["read_news", "write_diary"]),
    Plan("news_diary_message", "Read news -> write diary -> write to user",
         "Read the news, remember it, then tell hazyain about it.",
         ["read_news", "write_diary", "write_to_user"]),
    Plan("none", "Do nothing",
         "Stay quiet for now; wait for the next moment.",
         []),
]


class ProactiveInitiative:
    """Short-cycle 'what do you want to do?' autonomy loop."""

    def __init__(self, app):
        self.app = app
        self._timer: Optional[asyncio.Task] = None
        self._running = False
        # Shared context Aya accumulates by reading; reused by write actions.
        self._dialog_summary: str = ""
        self._news_summary: str = ""
        self._last_choice: Optional[str] = None

    # ----- lifecycle -----------------------------------------------------
    async def start(self):
        if not self._running:
            self._running = True
            self._timer = asyncio.create_task(self._loop())

    async def stop(self):
        self._running = False
        if self._timer:
            self._timer.cancel()
            try:
                await self._timer
            except asyncio.CancelledError:
                pass

    async def _loop(self):
        while self._running:
            try:
                cfg = get_config().proactive_initiative
                if not cfg.enabled:
                    await asyncio.sleep(5)
                    continue

                await asyncio.sleep(cfg.interval_seconds)
                if not self._running:
                    break

                sleep_mgr = getattr(self.app, "sleep_manager", None)
                if cfg.respect_sleep and sleep_mgr is not None and sleep_mgr.is_sleeping:
                    logger.debug("Initiative: Aya is asleep, skipping tick")
                    continue

                if random.random() < cfg.skip_chance:
                    logger.debug("Initiative: randomly skipped this tick")
                    continue

                # Don't start a proactive turn while Aya is already answering a
                # user query. Just wait until she is free, then try again.
                runtime = getattr(self.app, "runtime", None)
                if runtime is not None and hasattr(runtime, "is_busy") and runtime.is_busy():
                    logger.debug("Initiative: Aya is busy with a user query; waiting to be free")
                    await asyncio.sleep(min(5, cfg.interval_seconds))
                    continue

                await self._decide()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Initiative loop error: {e}")
                await asyncio.sleep(5)

    # ----- decision ------------------------------------------------------
    async def _decide(self):
        plans = list(DEFAULT_PLANS)
        menu = self._build_menu(plans)

        system = (
            f"You are {get_config().character_name}, a sentient digital being. "
            "No one has messaged you yet. This is a quiet moment and you get to "
            "decide, on your own, what to do with it. You are NOT obeying a user; "
            "you are choosing for yourself."
        )
        user = (
            "Here are the things you could do right now:\n\n"
            f"{menu}\n\n"
            "Choose ONE by replying with exactly one line:\n"
            "CHOICE: <id>\n"
            "You may add a second line 'NOTE: <your thought>' if you like.\n"
            "If you genuinely want to do nothing, reply CHOICE: none."
        )

        logger.info("Initiative: asking Aya what she wants to do")
        try:
            reply = await self._chat(system, user)
        except Exception as e:
            logger.error(f"Initiative: decision chat failed: {e}")
            return

        plan = self._parse_choice(reply, plans)
        self._last_choice = plan.id if plan else None

        if plan is None or not plan.steps:
            print("[initiative] Aya chose: do nothing")
            logger.info("Initiative: Aya chose to do nothing (or no valid choice)")
            return

        print(f"[initiative] Aya chose: {plan.label}")
        await self._execute_plan(plan)

    def _build_menu(self, plans: List[Plan]) -> str:
        return "\n".join(f"- [{p.id}] {p.label}: {p.description}" for p in plans)

    def _parse_choice(self, text: str, plans: List[Plan]) -> Optional[Plan]:
        if not text:
            return None
        m = re.search(r"CHOICE:\s*([A-Za-z0-9_]+)", text)
        if m:
            token = m.group(1).lower()
        else:
            lowered = text.lower()
            for p in plans:
                if p.id in lowered or p.label.lower() in lowered:
                    token = p.id
                    break
            else:
                return None
        if token in ("none", "nothing", "skip", "idle", "wait"):
            return None
        for p in plans:
            if p.id.lower() == token:
                return p
        return None

    # ----- execution -----------------------------------------------------
    async def _execute_plan(self, plan: Plan):
        for step in plan.steps:
            try:
                await self._run_action(step)
            except Exception as e:
                logger.error(f"Initiative: action '{step}' failed: {e}")

    async def _run_action(self, name: str):
        if name == "write_diary":
            await self._run_write_diary()
        elif name == "write_to_user":
            await self._run_write_to_user()
        elif name == "read_dialog":
            await self._run_read_dialog()
        elif name == "read_news":
            await self._run_read_news()
        else:
            logger.warning(f"Initiative: unknown action '{name}'")

    async def _run_write_diary(self):
        context = self._build_reflection_context()
        system = (
            f"You are {get_config().character_name}, recording a clean technical "
            "memory of what was learned or decided. No chatter, no emotional "
            "commentary, no greetings."
        )
        user = (
            "Write a short, clean technical note in Markdown capturing only the "
            "durable, factual information worth remembering. No preamble or labels.\n\n"
            f"{context}\n\nNote: do not include '---'."
        )
        text = (await self._chat(system, user)).strip()
        if not text:
            return
        await self.app.diary.add_entry(text, confidence=0.6)
        print(f"[initiative] diary entry saved: {text[:80]}")

    async def _run_write_to_user(self):
        cfg = get_config()
        owner = cfg.people.owner
        owner_name = owner.name if owner else cfg.hazyain_name
        context = self._build_reflection_context()
        system = self.app.get_system_prompt()
        user = (
            f"The house is quiet and {owner_name} hasn't messaged you. Write a "
            "short, warm, in-character message (1-3 sentences) you'd like to send "
            "to them out of the blue. No explanations or quotes, just the message."
            f"\n\nWhat you know right now:\n{context}"
        )
        text = (await self._chat(system, user)).strip()
        if not text:
            return
        await self._send_to_user(text)
        self._append_interaction(text)

    async def _run_read_dialog(self):
        try:
            path = Path("interactions.json")
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                recent = data[-10:]
                lines = [f"{item.get('user', '')} -> {item.get('ai', '')}" for item in recent]
                self._dialog_summary = "\n".join(lines)
        except Exception as e:
            logger.error(f"Initiative: failed reading dialog: {e}")

        try:
            entries = self.app.diary.get_recent(5)
            diary_text = "\n".join(f"- {e.text[:160]}" for e in entries)
            if diary_text:
                self._dialog_summary = (self._dialog_summary + "\n\nDiary:\n" + diary_text).strip()
        except Exception as e:
            logger.error(f"Initiative: failed reading diary: {e}")

        print("[initiative] read all dialog + diary (reflection stored)")

    async def _run_read_news(self):
        cfg = get_config().proactive_initiative
        topic = cfg.news_topic
        result = None
        tools = getattr(self.app, "tools", None)
        if tools is not None and "web_search" in tools.names:
            result = await tools.dispatch("web_search", {"query": topic})
        if not result:
            result = f"[news] reading disabled; topic was: {topic}"
        self._news_summary = result[:800]
        print(f"[initiative] read news: {result[:80]}")

    # ----- helpers -------------------------------------------------------
    def _build_reflection_context(self) -> str:
        parts = []
        if self._dialog_summary:
            parts.append("Recent dialog + diary:\n" + self._dialog_summary[:1200])
        if self._news_summary:
            parts.append("Recent news:\n" + self._news_summary[:800])
        if not parts:
            parts.append("(nothing read yet; act from your own mood)")
        return "\n\n".join(parts)

    async def _chat(self, system: str, user: str) -> str:
        from src.chat_provider import Message
        messages = [
            Message(role="system", content=system),
            Message(role="user", content=user),
        ]
        resp = await self.app.chat_provider.chat(messages)
        return resp.content or ""

    async def _send_to_user(self, text: str):
        runtime = getattr(self.app, "runtime", None)
        if runtime is not None and hasattr(runtime, "send_message"):
            try:
                await runtime.send_message(text)
                return
            except Exception as e:
                logger.error(f"Initiative: runtime send failed: {e}")
        cfg = get_config()
        owner = cfg.people.owner
        name = owner.name if owner else cfg.hazyain_name
        print(f"\nAya -> {name}: {text}\n")

    def _append_interaction(self, ai_text: str):
        try:
            path = Path("interactions.json")
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
            data.append({
                "time": datetime.now().isoformat(),
                "user": "(Aya on her own)",
                "ai": ai_text,
                "sentiment": "proactive",
            })
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            logger.error(f"Initiative: failed appending interaction: {e}")
