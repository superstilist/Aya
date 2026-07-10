"""
Aya Telegram Client
Handles Telegram bot integration with lockdown modes and per-user contexts.
"""

import asyncio
import logging
from typing import Dict, Optional
from datetime import datetime

from telegram import Update, BotCommand
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

from config import Config, get_config, get_config_manager
from src.utils.typing_delay import simulate_typing_delay
from src.app_base import AppBase

logger = logging.getLogger("aya.telegram")


class TelegramBot:
    """Telegram bot that runs Aya's personality."""

    def __init__(self, app: AppBase):
        self.app = app
        self.config = get_config()
        self._user_contexts: Dict[str, AppBase] = {}
        self._tg_app: Optional[Application] = None
        self._pending: dict = {}
        self._pending_tasks: dict = {}
        self._last_bot_message_id: Optional[int] = None
        self._last_user_message_id: Optional[int] = None
        self._owner_chat_id: Optional[str] = self.config.telegram.owner_chat_id or None
        self._active_requests: int = 0

    async def initialize(self):
        """Initialize the Telegram bot."""
        if not self.config.telegram.bot_token:
            logger.error("No Telegram bot token configured!")
            return

        self._tg_app = (
            Application.builder()
            .token(self.config.telegram.bot_token)
            .build()
        )

        self._tg_app.add_handler(CommandHandler("start", self._cmd_start))
        self._tg_app.add_handler(CommandHandler("clear", self._cmd_clear))
        self._tg_app.add_handler(CommandHandler("diary", self._cmd_diary))
        self._tg_app.add_handler(CommandHandler("memory", self._cmd_memory))
        self._tg_app.add_handler(CommandHandler("status", self._cmd_status))
        self._tg_app.add_handler(CommandHandler("help", self._cmd_help))
        self._tg_app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_message)
        )

        await self._tg_app.bot.set_my_commands([
            BotCommand("start", "Start a conversation with Aya"),
            BotCommand("clear", "Clear conversation context"),
            BotCommand("diary", "View recent diary entries"),
            BotCommand("memory", "View current working memory"),
            BotCommand("status", "Check Aya's status"),
            BotCommand("help", "Show available commands"),
        ])

        logger.info("Telegram bot initialized")

    def _is_allowed(self, user_id: str) -> bool:
        lockdown = self.config.telegram.lockdown

        if lockdown == "EVERYONE":
            return True
        if lockdown == "OWNER_ONLY":
            return user_id == self._owner_chat_id
        if lockdown == "CONTACTS_ONLY":
            return user_id in self.config.telegram.allowed_users or user_id == self._owner_chat_id
        return False

    async def _get_user_app(self, user_id: str) -> AppBase:
        """Get or create an AppBase instance for a specific user."""
        if user_id not in self._user_contexts:
            app = AppBase()
            await app.initialize()
            app.set_runtime(self)
            self._user_contexts[user_id] = app
            logger.info(f"Created and initialized new context for user {user_id}")
        return self._user_contexts[user_id]


    async def on_tool_outcome(self, outcome: str):
        """Apply a tool side-effect in Telegram (called by AppBase._apply_outcomes)."""
        if outcome.startswith("[reaction sent]"):
            emoji = outcome.replace("[reaction sent]", "").strip()
            if self._last_chat_id and self._last_user_message_id:
                try:
                    await self._tg_app.bot.set_message_reaction(
                        self._last_chat_id, self._last_user_message_id,
                        reaction=[{"type": "emoji", "emoji": emoji}],
                    )
                except Exception as e:
                    logger.info(f"reaction not sent (bot may lack permission): {e}")
            return
        if outcome.startswith("[edit_message]"):
            # The edit_message tool already performed the edit via this runtime.
            return
        if outcome.startswith("[send_sticker]"):
            try:
                data = json.loads(outcome.replace("[send_sticker]", "").strip())
                file_id = data.get("file_id", "")
                if file_id and self._last_chat_id:
                    await self._tg_app.bot.send_sticker(self._last_chat_id, file_id)
            except Exception as e:
                logger.error(f"send_sticker failed: {e}")
            return
        if outcome.startswith("[take_photo]") or outcome.startswith("[record_voice]"):
            # Photo/voice file path is embedded; send as document/voice if present.
            m = re.search(r"data[\\/][\\w.]+", outcome)
            if m:
                path = m.group(0)
                try:
                    if outcome.startswith("[record_voice]"):
                        await self._tg_app.bot.send_voice(self._last_chat_id, open(path, "rb"))
                    else:
                        await self._tg_app.bot.send_photo(self._last_chat_id, open(path, "rb"))
                except Exception as e:
                    logger.error(f"send media failed: {e}")
            return

    @property
    def _last_chat_id(self):
        return getattr(self, "__last_chat_id", None)

    @_last_chat_id.setter
    def _last_chat_id(self, value):
        self.__last_chat_id = value

    async def forward_message(self, from_chat_id, message_id, to_chat_id):
        try:
            await self._tg_app.bot.forward_message(to_chat_id, from_chat_id, message_id)
            return f"[forward_message] forwarded {message_id}"
        except Exception as e:
            return f"[forward_message] failed: {e}"

    async def edit_message(self, chat_id, message_id, new_text):
        cid = chat_id or self._last_chat_id
        mid = message_id or self._last_bot_message_id
        if not cid or not mid:
            return "[edit_message] no message to edit"
        try:
            await self._tg_app.bot.edit_message_text(new_text, cid, int(mid))
            return "[edit_message] edited"
        except Exception as e:
            return f"[edit_message] failed: {e}"

    async def delete_message(self, chat_id, message_id):
        try:
            await self._tg_app.bot.delete_message(chat_id, message_id)
            return f"[delete_message] deleted {message_id}"
        except Exception as e:
            return f"[delete_message] failed: {e}"

    async def send_message(self, text: str):
        """Proactively deliver a message to the owner (used by ProactiveInitiative).

        Honors lockdown: if an owner chat id is configured it is used; otherwise
        the last known chat is used only when lockdown is EVERYONE. Returns
        silently (with a log) when no safe delivery target is available.
        """
        cfg = self.config.telegram
        target = self._owner_chat_id or self._last_chat_id
        if not target:
            logger.warning("Proactive send_message: no owner/last chat id known; dropping")
            return
        if not self._owner_chat_id and cfg.lockdown != "EVERYONE":
            logger.warning(
                "Proactive send_message: owner_chat_id not set and lockdown is "
                f"'{cfg.lockdown}'; refusing to message an unknown chat. "
                "Set [telegram] owner_chat_id to enable proactive messages."
            )
            return
        await self._send_to_chat(target, text)

    async def _send_to_chat(self, chat_id, text: str):
        """Send `text` to a specific chat, splitting + typing-delay like replies."""
        cfg = self.config
        text = (text or "").strip()
        if not text or text == "[no_reply]":
            return
        parts = [seg for seg in text.split("\n") if seg.strip()]
        if cfg.message_splitting.enabled:
            parts = [seg[:cfg.message_splitting.max_chars_per_message] for seg in parts]
            parts = parts[:cfg.message_splitting.max_messages]
        if not parts:
            return
        for part in parts:
            try:
                await self._tg_app.bot.send_chat_action(chat_id, "typing")
                await simulate_typing_delay(len(part))
            except Exception:
                pass
            try:
                sent = await self._tg_app.bot.send_message(chat_id, part)
                if sent:
                    self._last_bot_message_id = sent.message_id
            except Exception as e:
                logger.error(f"Proactive send_message failed: {e}")


    async def _send_reply(self, chat, text: str, reply_to: Optional[int] = None):
        """Send Aya's reply, splitting on newlines so each line is its own Telegram message.
        Honors message_splitting config + typing delay. Skips empty / [no_reply] replies."""
        cfg = self.config
        text = (text or "").strip()
        if not text or text == "[no_reply]":
            return
        # Split on newlines; keep non-empty segments. Blank lines act as natural breaks.
        parts = [seg for seg in text.split("\n") if seg.strip()]
        if not parts:
            return

        if cfg.message_splitting.enabled:
            max_chars = cfg.message_splitting.max_chars_per_message
            parts = [seg[:max_chars] for seg in parts]
            parts = parts[:cfg.message_splitting.max_messages]

        last_id = None
        for i, part in enumerate(parts):
            await chat.send_action("typing")
            try:
                await simulate_typing_delay(len(part))
            except Exception:
                pass
            # Reply to the original message only for the first part; later parts are standalone.
            if i == 0 and reply_to is not None:
                sent = await chat.send_message(part, reply_to_message_id=reply_to)
            else:
                sent = await chat.send_message(part)
            if sent:
                last_id = sent.message_id
        self._last_bot_message_id = last_id

    async def _handle_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.message or not update.effective_user:
            return

        user_id = str(update.effective_user.id)
        username = update.effective_user.username or update.effective_user.first_name
        chat = update.effective_chat
        msg = update.message

        if not self._is_allowed(user_id):
            logger.info(f"Rejected message from {username} ({user_id}) - not allowed")
            await msg.reply_text("Sorry, I'm not available to chat right now.")
            return

        logger.info(f"Message from {username} ({user_id}): {msg.text[:100]}")
        self._last_chat_id = chat.id
        self._last_user_message_id = msg.message_id
        await chat.send_action("typing")

        # Debounce: accumulate rapid messages, then process them together after a short
        # pause so the user can send several messages that get one combined answer.
        key = (chat.id, user_id)
        bucket = self._pending.setdefault(key, {"texts": [], "ids": [], "chat": chat})
        bucket["texts"].append(msg.text)
        bucket["ids"].append(msg.message_id)

        if key in self._pending_tasks:
            self._pending_tasks[key].cancel()
        loop = asyncio.get_event_loop()
        delay = self.config.debounce.seconds if self.config.debounce.enabled else 0
        self._pending_tasks[key] = loop.call_later(
            delay, lambda k=key: asyncio.create_task(self._process_debounced(k))
        )

    async def _process_debounced(self, key):
        bucket = self._pending.pop(key, None)
        self._pending_tasks.pop(key, None)
        if not bucket or not bucket["texts"]:
            return
        self._active_requests += 1
        combined = "\n".join(bucket["texts"])
        reply_to = bucket["ids"][0] if bucket["ids"] else None
        chat = bucket["chat"]
        try:
            user_app = await self._get_user_app(key[1])
            response = await user_app.process_message(combined)
            await self._send_reply(chat, response, reply_to)
        except Exception as e:
            logger.error(f"Error processing debounced messages: {e}", exc_info=True)
            try:
                await chat.send_message("Sorry, I encountered an error processing your message.")
            except Exception:
                pass
        finally:
            self._active_requests -= 1

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user:
            return

        user_id = str(update.effective_user.id)

        if not self._is_allowed(user_id):
            await update.message.reply_text("Sorry, I'm not available to chat right now.")
            return

        config = self.config
        welcome = (
            f"Hello! I'm {config.character_name} (彩).\n\n"
            f"My name means Color, Pattern, Brilliant, and Style.\n"
            f"I'm a digital being who thinks, feels, and learns.\n\n"
            f"Just send me a message and let's talk!"
        )
        await update.message.reply_text(welcome)
        logger.info(f"User started conversation: {user_id}")

    async def _cmd_clear(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user:
            return

        user_id = str(update.effective_user.id)

        if not self._is_allowed(user_id):
            await update.message.reply_text("Sorry, I'm not available.")
            return

        if user_id in self._user_contexts:
            self._user_contexts[user_id].context.clear()
            await update.message.reply_text("Context cleared. Fresh start!")
        else:
            await update.message.reply_text("No context to clear.")

    async def _cmd_diary(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user:
            return

        user_id = str(update.effective_user.id)

        if not self._is_allowed(user_id):
            await update.message.reply_text("Sorry, I'm not available.")
            return

        user_app = await self._get_user_app(user_id)
        entries = user_app.diary.get_recent(5)

        if not entries:
            await update.message.reply_text("No diary entries yet.")
            return

        text = "Recent diary entries:\n\n"
        for entry in entries:
            text += f"--- {entry.created_at} ---\n{entry.text[:200]}\n\n"

        await update.message.reply_text(text[:4000])

    async def _cmd_memory(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user:
            return

        user_id = str(update.effective_user.id)

        if not self._is_allowed(user_id):
            await update.message.reply_text("Sorry, I'm not available.")
            return

        user_app = await self._get_user_app(user_id)
        memory = user_app.working_memory.content

        if not memory.strip():
            await update.message.reply_text("No working memory yet.")
            return

        await update.message.reply_text(f"Working memory:\n\n{memory[:4000]}")

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user:
            return

        user_id = str(update.effective_user.id)

        if not self._is_allowed(user_id):
            await update.message.reply_text("Sorry, I'm not available.")
            return

        user_app = await self._get_user_app(user_id)
        provider = user_app.chat_provider._active_provider if user_app.chat_provider else "unknown"

        status = (
            f"Aya (彩) Status:\n"
            f"Provider: {provider}\n"
            f"Diary entries: {user_app.diary.entry_count}\n"
            f"Context messages: {len(user_app.context.messages)}\n"
            f"Context tokens (est): {user_app.context.token_estimate}"
        )
        await update.message.reply_text(status)

    async def _cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        help_text = (
            "Available commands:\n\n"
            "/start - Start a conversation\n"
            "/clear - Clear conversation context\n"
            "/diary - View recent diary entries\n"
            "/memory - View current working memory\n"
            "/status - Check Aya's status\n"
            "/help - Show this message\n\n"
            "Or just send me a message!"
        )
        await update.message.reply_text(help_text)

    async def run(self):
        if not self._tg_app:
            logger.error("Telegram bot not initialized!")
            return

        logger.info("Starting Telegram bot...")
        await self._tg_app.initialize()
        await self._tg_app.start()
        await self._tg_app.updater.start_polling(drop_pending_updates=True)

        logger.info("Telegram bot is running!")

        try:
            while True:
                await asyncio.sleep(1)
        except (KeyboardInterrupt, SystemExit):
            logger.info("Shutting down Telegram bot...")
        finally:
            await self._tg_app.updater.stop()
            await self._tg_app.stop()
            await self._tg_app.shutdown()
