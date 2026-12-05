---
name: native
description: Aya's own native tools — memory, state, Telegram, media, web, time.
provides:
  - diary
  - diary_create_write
  - diary_edit_write
  - diary_delete
  - diary_read
  - diary_search_similar
  - diary_research
  - memory
  - working_memory_read
  - working_memory_write
  - working_memory_consolidate
  - working_memory_clear
  - telegram
  - telegram_send
  - telegram_contacts
  - telegram_chat_history
  - telegram_control
  - media
  - media_process
  - media_download
  - media_save
  - media_search
  - media_send
  - image_text
  - web
  - web_search
  - web_fetch
  - deep_research
  - time
  - time_now
  - time_since
  - calculate
  - data_peek
  - time_fetch
  - weather_fetch
  - geo_fetch
  - aya_timer
  - proactive
  - proactive_wait
  - proactive_stop
  - browser
  - files
  - env
  - execute
  - agent_task
  - skill
---

# Native tools

These are Aya's own tools. They run inside the Aya process against her real
state: the diary, working memory, emotional state, the media vault and the
Telegram account she is logged into.

## Reaching for them

- Something worth remembering later → `diary_create_write`, not a note in
  your reply. Search before writing; duplicates make recall worse.
- Something the owner will need soon → `working_memory_write`.
  It survives restarts; the chat window does not.
- Anything the owner must *see* → `telegram_send` or the `media_*` family.
  Describing an image you could have sent is a failure.
- Facts about the world that may have changed → `web_search` or
  `web_fetch`. Do not answer from memory when a lookup is cheap.
- Long questions with several sources → `deep_research` once, not five
  separate searches.

## The base pack

These four are cheap, offline, and always available. Reach for them before
thinking, not after.

- `time_now` — before any "today", "now", "tonight", weekday, or age of a
  message. Defaults to Europe/Prague, which is your own clock. Pass a
  `timezone` for the owner's other places.
- `time_since` — "how long since we talked", "how many days until". Never
  do date arithmetic in your head; you will be wrong about month lengths.
- `calculate` — any sum, percentage, or unit conversion the answer depends
  on. Also handles `12 km to mi`, `5 GB to MB`, `2.5 h to min`. An answer
  the owner might check deserves a tool, not mental arithmetic.
- `data_peek` — what is actually inside a file before you claim anything
  about it: CSV columns and sample rows, JSON keys and shape, text head.
  Use it before `env(action="python")` when you only need to look.

## Seeing the web

- `browser` — one tool, two browsers. `mode='auto'` (default) uses the
  Camoufox window on the owner's PC and falls back to sandbox Chromium when
  the host bridge is offline; `mode='host'` requires Camoufox; `mode='sandbox'`
  forces headless Chromium.
  - **Host/Camoufox** is your own real browser: separate profile and identity
    that belong to you, cookies and logins survive between calls. This is the
    one for anything behind a login, and the one sites do not treat as a bot.
    Check `status` first; if the bridge is not running it says so — tell the
    owner to start `start_host_bridge.bat` instead of giving up. If
    `installed` is false, the owner needs `python -m camoufox fetch`.
  - **Sandbox Chromium** is cheap and safe but a stranger: no logins, and bot
    walls block it. Prefer `extract`: it returns the visible text **and every
    link**, so you navigate by href instead of guessing selectors.
  - Camoufox is deliberately not the owner's browser — separate executable,
    separate profile — so you may only touch this window, never the owner's
    own profile, tabs or history.

## Hands and workspace

- `files` — `read`, `edit`, `create`, `delete`, `peek` inside the workspace.
  `peek` shows CSV columns, JSON shape or a text head; use it before `env`.
- `env` — `list`, `read`, `write`, `delete`, `exec`, `python`, `git_status`,
  `git_diff` in the sandbox. `exec` runs shell, `python` runs Python source.
- `execute` — one-shot Python or shell in the sandbox when `env` is more
  ceremony than the task needs.
- `agent_task` — hand a self-contained coding job to the separate harness
  service; it survives your turn, so it is for work longer than a few steps.
- `memory` — `sleep`/`wake` and cache control, for when recall feels stale.

## Restraint

Every call costs a round trip. Batch what can be batched, skip what the
model already knows, and never call a tool to confirm something you just
learned from another tool's result.
