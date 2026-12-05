# Aya — How It All Works

Aya is a FastAPI server (`aya/api/app.py`, launched by `main.py`) plus an
optional Telegram user-account client. Clients talk to the server over an
OpenAI-compatible HTTP API. Memory, state and the proactive loop run
server-side.

---

## 1. Request flow (`/v1/chat/completions` and `/stream`)

1. The client sends a JSON body. `user` is the nickname written to working
   memory; `context_id` scopes recent conversation; `source` selects the
   tool and prompt profile (for example `telegram`).
2. The server records activity and sends the messages straight to 9Router via
   `aya/router_client.py` using `ENDPOINT` + `MODEL_KEY` from `.env`.
3. `_build_system_prompt_for_request()` assembles:
   - every file in `aya/prompts/` (`core.md`, `mind.md`, `personality.md`,
     `appearance.md`, `diary.md`, `sleep.md`, …),
   - tool documentation,
   - `<aya_state>` and `<working_memory>`,
   - `<your_diary>` - the top hybrid-search memories for the latest user turn.
4. `build_chat_history()` takes the last 30 in-window turns and inserts them
   into `messages` before the current user turn - the provider sees ordinary
   chat history, not a JSON blob in the system prompt.
5. `RouterClient` returns the reply (or yields raw SSE chunks for `/stream`).
   Errors such as 429 are forwarded with their status - there is no failover
   to another model or provider.
6. XML tool calls (`<tool name="..."><args>{...}</args></tool>`) are executed
   and fed back to the model for up to five rounds.
6. The exchange is appended to recent conversation context.

---

## 2. Diary (long-term memory) — `aya/memory/diary/`

- **Source of truth**: one Markdown file per entry in
  `data/diary/<timestamp_ms>.md`. Frontmatter is a single JSON object
  (`confidence`, `score`, `usageCount`, `lastUsed`, `createdAt`,
  `updatedAt`, plus `source`, `memoryType`, `pinned`, `mergedFrom`).
- **Engine** (`DiaryEngine`): `add()` / `add_async()`, `query()`,
  `get_context()`, `delete_async()`, `run_sleep()`, `sync_index()`,
  `rebuild_index()`, `status()`.
  `get_context()` returns relevant memories wrapped as
  `<memory id="...">...</memory>` and bumps their usage counters.
- **Embeddings** (`aya/memory/vector/embeddings.py`): OpenAI-compatible
  `/v1/embeddings` client, defaulting to
  `gemini/gemini-embedding-2-preview` (3072 dimensions). `HashEmbeddingProvider`
  is the deterministic offline fallback used by tests.
- **Vector store** (`aya/memory/vector/stores.py`): Qdrant over its REST API
  (collection `aya_diary` by default). Point ids are deterministic UUIDv5
  values derived from the diary `entry_id`, which stays in the payload.
  If Qdrant is unreachable at startup, a persistent JSON cosine store in
  `data/vector/` is used instead.
- **Index sync** (`aya/memory/diary/index.py`): tracks indexed entry ids and
  the embedding fingerprint in `data/vector/<collection>_indexed.json`.
  A changed model or backend triggers a rebuild.
- **Retriever** (`DiaryRetriever`): hybrid score =
  `0.60·similarity + 0.15·confidence + 0.20·recency + 0.05·usage`, where
  similarity is the larger of vector cosine and lexical overlap. Entries
  without a vector still participate through the lexical path. The store holds
  an unlimited number of diary entries; each prompt injects the 12 most relevant
  via embeddings.
- **Sleep consolidation** (`DiaryConsolidator`, `POST /memory/sleep`):
  merges near-duplicates (LLM summary when available, rule-based otherwise),
  prunes low-confidence stale entries, protects pinned/high-confidence facts,
  and lowers the confidence of contradicted older entries. Merged entries are
  re-indexed and source vectors are deleted.

Entry sources include `manual` (API), `telegram_command`, `tool_diary_create`
and `working_memory_consolidation`.

---

## 3. Working memory (tasks / goals / nickname) — `aya/core/working_memory.py`

Persisted in `data/working/working_memory.json`. Holds the user nickname,
known nicknames, tasks, goals, recent per-context conversation, actions and
location. The nickname comes from the request `user` field, not config.
Its live part is **current memory**: last 30 turns within 1 hour. Older
knowledge lives in the diary embeddings layer. API: `GET/PUT /memory/working`.

---

## 3b. Instant memory (Telegram chat template) — `aya/api/instant_memory.py`

The last 60 Telegram turns (default 140k-token conservative budget) rendered as
a normal OpenAI `messages` array and saved to
`data/instant_memory/telegram_<chat_id>.json`. This is the instant layer used by
the Telegram brain responder and proactive decisions. API:
`GET /memory/instant?target=...&save=1`, `DELETE /memory/instant?target=...`.
`[instant_memory] max_messages` / `max_tokens` in `config.toml` override the
defaults; `AYA_INSTANT_MEMORY_MESSAGES` / `AYA_INSTANT_MEMORY_MAX_TOKENS` take
precedence.

---

## 4. State (Aya's feelings/body) — `aya/core/state.py`

Persisted in `data/working/state.json` as `emotional_state` and
`physical_state`. API: `GET/PUT /state`.

---

## 5. Proactive loop — `aya/api/helpers.py`

`_background_loop()` wakes every 10 seconds and:

1. **Timer dispatch** (`_maybe_fire_timers`): due entries from
   `data/working/timers.json` are moved into `app.state.proactive_messages`
   with `source: timer`, then removed. Timers keep their commitment even when
   proactive mode is off, but mute/sleep still silence them.
2. **Telegram want-check** (when enabled): for each quiet private chat, asks
   the model whether Aya genuinely wants to say something. The decision prompt
   is an explicit if/else chain (planned task -> relationship moment ->
   `[no_reply]`), recent chat turns travel as normal OpenAI `user`/`assistant`
   messages from the instant-memory window (last 60, 140k-token budget), and
   Aya may start or continue a dialogue without waiting for a fresh user reply.
   Allowed tools are restricted, per-chat gaps, daily limits and backoff are
   enforced, and the result is queued in `app.state.proactive_messages` for the
   Telegram client to send. Loops are bounded by a time budget and stop on
   repeated identical tool calls or repeated message text.
3. **Self-reflection** (`_maybe_proactive`): after `idle_minutes` without a
   request and `cooldown_minutes` since the last proactive run, Aya may use
   tools (diary, working memory, web) and emit a message or `[stop]`. In agent
   mode the instruction demands the same if/else planning and offers
   `aya_timer` / `working_memory_write` so future steps become scheduled work
   instead of another loop. Owner chat memory is included as normal
   conversation messages.
4. **Memory flush** every `memory_flush_minutes`: updates the working-memory
   timestamp and expires old diary query-cache entries.

The owner can pause all of this with `/mute`, `/proactive off` or the
`proactive_stop` tool. Mute and proactive state live in the shared
`data/telegram_control.json` store, so API and Telegram agree.

---

## 6. Inference — one native 9Router API

- `aya/env_config.py` loads `.env` once and exposes `ENDPOINT`, `API_KEY`,
  `MODEL_KEY` as `RouterSettings`.
- `aya/router_client.py` is the only chat path. It POSTs to
  `{ENDPOINT}/chat/completions` with a Bearer key, supports non-streaming and
  raw SSE streaming, and is a process-wide singleton shared by routes, tools
  and proactive loops.
- The provider is reported as `9router`; `/v1/models` returns exactly one model.
- There is no provider registry, no adapters, no combos, no quota and no
  multi-model failover. A 429 from 9Router is passed through to the caller.

---

## 6b. Standalone Coding Agent Harness — `harness/`

- Independent Rust service (`aya-harness`) on port `8091` with SQLite persistence
  (`data/harness/harness.sqlite`), SSE streaming, and an integrated React/Vite
  coding workspace UI (`harness/web/`).
- Replaces external OpenCode/ToolPack completely: native file tools (`glob`,
  `grep`, `file_read`, `file_write`, `file_edit`), streaming `shell_exec`,
  isolated `sandbox`, `git_*`, `web_search`/`web_fetch`, `skill`, `mcp__*`, and
  HMAC-proxied `credentials`.
- Aya communicates over HTTP (`aya/harness_client.py`, `aya/harness_runner.py`,
  `agent_task` / `harness_chat`, and `/tool`). See `docs/architecture.md` and
  `harness/API.md` for details.

---

## 6c. Media processing — `aya/media/`

- Local only: Pillow for images, faster-whisper for audio/voice, ffmpeg/ffprobe
  for video metadata, one frame and the audio track.
- Telegram `messagePhoto`, `messageAudio`, `messageVoice`, `messageVideo`,
  `messageVideoNote` and media documents are downloaded via TDLib and appended
  as a short note to the text sent to the brain.
- Also exposed as `media_process` and `/media <path>`.
- Animated Lottie stickers are rendered to PNG frames by `rlottie-python` before
  the vision model sees them.
- Descriptions are kept in a separate `media_notes` index in `telegram_chats.json`
  so later questions about older photos still find them.
- Fetching an image on request is a separate path: `web_search` with
  `search_type=image` queries Openverse and Wikimedia Commons (keyless) and each
  hit's `url` is the direct asset; `media_download` streams that URL into the
  vault (`aya/tools/runtime.py`), then `media_send` queues it. The outbox item
  carries `source: manual`, so the proactive cooldown/interaction gates do not
  swallow it, and the Telegram client delivers it as its own message.

---

## 7. Telegram client — `aya/telegram/`

- `user_client.py` wraps TDLib (`tdjson`) with a persistent session directory
  and a receive pump.
- `autoreply.py` watches incoming messages, batches quick follow-ups, shows
  typing indicators scaled to reply length, sends threaded replies, and
  handles owner commands locally. It also reads reaction updates: tdjson
  reports them as `updateMessageInteractionInfo` (full current state in
  `interaction_info.reactions`), with `updateMessageReactions` accepted too.
  Reactions on Aya's own messages are recorded in the chat store, folded into
  the relationship profile, and (unless muted/paused, rate-limited by
  `reaction_reply_gap_seconds`) answered by one brain call.
- `control.py` persists allowlist, mute, owner, group and proactive settings.
- `credentials.py` receives `/tgcode` and `/tgpass` from the web CLI and feeds
  them to the waiting TDLib login thread.
- `chat_store.py` records private-chat history for proactive decisions and
  prompt context, including reply/forward metadata and reaction events.
- `core/timers.py` stores one-shot scheduled actions (`data/working/timers.json`)
  that `aya_timer` creates and the background loop delivers.
- `relationships.py` keeps one persistent profile per person (type, closeness,
  trust, boundaries, preferences, shared memories, emotional history) and lets
  interactions drift Aya's own mood. Profiles are injected into the Telegram
  system prompt as `<relationship_context>`, and durable facts are mirrored
  into the `entities.py` memory graph.
- `audit.py` appends every `telegram_control` action to
  `data/telegram_audit.jsonl` (actor, chat, payload).
- `recycle.py` snapshots messages before deletion so `restore` can resend them.

The model drives all of it through one tool, `telegram_control`
(`aya/tools/runtime.py`): inspect (`search`, `read`, `history`, `chat_info`),
act (`send`, `edit`, `delete`, `clean`, `forward`, `resend`, `react`, `pin`,
`unpin`), and people (`user_card`, `restore`). New TDLib calls live in
`user_client.py`; destructive actions check `can_be_deleted_for_all_users`
first and never report success that Telegram did not confirm.

Owner commands: `/help`, `/status`, `/whoami`, `/mute`, `/unmute`, `/auto`,
`/proactive`, `/groups`, `/allow`, `/deny`, `/allowlist`, `/diary`, `/forget`.

---

## 8. Other endpoints

- `GET /` (JSON, or black-and-white web CLI for browsers), `/health`, `/info`
- `POST /dashboard/command` (run a CLI command, including `/tgcode`)
- `GET /v1/models` (single 9Router model)
- `GET/POST /memory/diary`, `GET /memory/diary/search`,
  `DELETE /memory/diary/{entry_id}`
- `GET /memory/vector/status`, `POST /memory/vector/rebuild`
- `POST /memory/sleep`
- `GET/PUT /state`, `GET/PUT /memory/working`
- `GET /proactive/poll`, `POST /proactive/result`
