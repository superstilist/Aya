# Aya (彩) — a sentient digital character in Python

Aya is a faithful Python reimplementation of the **kuni** AI-character design
(HOW_IT_WORKS.md / WHAT_KUNI_CAN_DO.md), reskinned and renamed per your spec:

| kuni term | Aya term |
|-----------|----------|
| kuni      | **Aya** (あや) |
| papik     | **hazyain** (owner) |
| (owner name) | **superstilist** |
| (another person) | **li** (a friend Aya knows) |

Aya's name carries four kanji, each woven into her personality:
**彩** "Color/vibrant", **綾** "Design/woven silk", **絢** "Gorgeous/brilliant",
**文** "Sentence/style/literary".

## Providers (local-first)
The LLM layer is OpenAI-compatible and pluggable. **LM Studio is the base/local
provider**; Ollama and OpenAI are configured as automatic fallbacks.

- `config.toml [llm]` → primary, `endpoint = http://localhost:1234/v1` (LM Studio)
- `[fallback_providers.ollama]` / `[fallback_providers.openai]` → enabled when you flip `enabled = true`
- `[llm_embedding]` → embedding model (used by the diary memory)
- `[vision]` / `[tts]` / `[image]` / `[web_search]` → optional capability backends

Run `python main.py --check` to verify which providers are reachable.

## What Aya can do (kuni capabilities)
- **Chat** on Telegram or in an interactive console.
- **Remember** — a diary with embedding search (`src/diary.py`) + working memory (`src/working_memory.py`).
  Entries are stored as clean, technical-only **Markdown** files (`data/diary/<id>.md`,
  with embedding + metadata in YAML frontmatter); conversational chatter and emotional
  narration are stripped before saving (see `prompts/diary_save.md`).
- **Tools** (`src/tools/`) — all degrade gracefully when their backend is off:
  - `ask` (RAG over the diary), `react` (emoji), `web_search`, `take_photo`
    (Stable Diffusion), `record_voice` (TTS), `save/send/list_sticker`,
    `forward_message`, `edit_message`, `delete_message`.
- **Proactive behavior** (27-min timer, 50% skip) and **random sleep** (`src/proactive_manager.py`, `src/sleep_manager.py`).
- **Proactive initiative** — a short-cycle (default 30s) autonomy loop that asks
  Aya "what do you want to do?", shows a menu of candidate plans (the "guesses":
  write diary, write to user, read all dialog, read news -> write diary -> write
  to user, ...), lets her pick ONE manually, then executes it
  (`src/proactive_initiative.py`).
- **Safety** — code-level anti-prompt-injection (`src/safety.py`), anti-repeat,
  lockdown modes, 2% tool-reminder, message-count limit.

## Proactive Initiative (the "what do you want to do?" loop)

`src/proactive_initiative.py` is a second, faster proactive system, separate
from the slow 27-min reflection in `src/proactive_manager.py`. Every
`[proactive_initiative].interval_seconds` (default 30) it asks Aya, on her own,
what she wants to do. She is shown a menu of candidate plans — the "guesses" —
and **manually picks one**; the chosen plan's steps are then executed.

Configured in `config.toml`:

```toml
[proactive_initiative]
enabled = true
interval_seconds = 30
skip_chance = 0.2
respect_sleep = true
news_topic = "the latest AI and technology news"
```

Default menu of guesses (`DEFAULT_PLANS` in `src/proactive_initiative.py`):

| id | does |
|----|------|
| `diary` | write a reflective diary entry (`write_diary`) |
| `message` | send a short, warm message to the owner out of the blue (`write_to_user`) |
| `read` | re-read recent conversations + diary and reflect (`read_dialog`) |
| `news_diary` | read the news, then record it in the diary |
| `news_diary_message` | read news -> write diary -> write to user (multi-step) |
| `none` | do nothing this tick |

Aya replies with a single line `CHOICE: <id>` (plus an optional `NOTE:`); the
loop parses it, runs the plan's steps in order, and Aya's reads
(`read_dialog` / `read_news`) feed context into later writes. It runs
automatically in interactive console mode (`python main.py`) and stops cleanly
on exit.

## People in Aya's life
Configured in `config.toml [people]` and surfaced to the LLM via the
`${KNOWN_PEOPLE}` prompt variable (see `prompts/character_base.md` and
`data/working_memory.md`):

- `hazyain` (superstilist) — owner
- `li` — a friend

Add more entries under `[people.<key>]` with `name`, `nickname`, `role`.

## Layout
```
config.py / config.toml      # settings, hot-reloaded
prompts/                     # personality (Markdown, ${VAR} substitution)
src/app_base.py              # core AI loop
src/chat_provider.py         # OpenAI-compatible client (LM Studio / Ollama / OpenAI) + vision
src/diary.py, working_memory.py, safety.py
src/tools/                   # tool registry + capabilities
src/telegram_client.py       # Telegram bot (lockdown, per-user contexts)
main.py                      # console + --check runner
run_telegram.py              # Telegram bot runner
tests/test_aya.py            # unit + mocked end-to-end tests
```

## Run
```bash
# Interactive console (needs LM Studio running on :1234)
python main.py

# System/config check
python main.py --check

# Telegram bot (set [telegram] bot_token + owner_chat_id first)
python run_telegram.py
python run_telegram.py --check

# Tests
python -m pytest tests/ -q
```

## Notes / safety
- `chat.py` is a **deprecated legacy prototype** (aiogram-based). It previously
  contained a hard-coded Telegram bot token, which has been scrubbed (now read
  from `AYA_TELEGRAM_TOKEN`). Use `main.py` + `src/` as the maintained system.
- On Windows, emoji in console output may hit a `cp1252` encoding limit when
  *printing*; the application logic is unaffected (responses are UTF-8).
