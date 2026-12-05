# Aya — Project Structure

How the code is organized and how execution flows.

---

## High-level layout

```
aya/
  api/
    app.py            FastAPI factory, lifespan, diary + control wiring
    auth.py           Bearer + signed-cookie auth, /auth/login
    dashboard.py      Black-and-white web CLI + command processor
    gui.py            Memory HTML views (/memory, /3d)
    shared.py         Shared imports, paths and caches
    helpers.py        Tool execution, proactive + background loops
    prompt_helpers.py System prompt assembly and diary context injection
    instant_memory.py Instant-memory chat rendering
    history.py        Current-memory window (count + age bound)
    routes/           system, inference, settings, memory, fallback,
                      router_proxy, harness, sdk
  core/
    config/           TOML config engine
    async_bridge.py   Shared event loop for sync call sites
    exceptions.py     AyaError / ConfigurationError
    info.py           System info payload + ASCII dashboard
    state.py          Persistent emotional/physical state
    timers.py         aya_timer scheduling
    working_memory.py Persistent working memory
  env_config.py       .env loading + 9Router settings
  model_router.py     Role-based model selection over the single endpoint
  router_client.py    Native 9Router chat client (only inference path)
  media/              Local image/audio/video/voice processing
    vault.py          SQLite media catalog + aya_media Qdrant index
    telegram_import.py Sticker-pack / saved-GIF importer
  memory/
    diary/            Diary engine, storage, retriever, index, consolidation
    vector/           Embedding providers + Qdrant/local vector stores
  prompts/            Persona, diary, sleep and conversation prompts
  skills/             SKILL.md groups (native, harness, morning)
  telegram/
    user_client.py    TDLib client with persistent session
    autoreply.py      Auto-reply loop + owner commands
    control.py        Persistent allowlist / mute / proactive settings
    chat_store.py     Private-chat history store
    config.py         Telegram credentials from .env
    login.py          Interactive auth providers
    prompts/          Chat-style and proactive prompts
  tools/
    runtime.py        Core tool registry + tools
    merged.py         Action-router groups (files, env, memory, web, ...)
    browser.py        Unified `browser` tool (Camoufox host / sandbox)
    host_browser.py   Camoufox host bridge client
    script_runner.py  Skill-script subprocess runner
    tools.md          Legacy full tool reference
main.py               Launcher: Telegram client + uvicorn
harness/              Standalone Rust coding agent + web UI
aya_sdk/              Script-side SDK for skill tools
```

---

## Inference flow

1. Request hits `POST /v1/chat/completions` (or `/stream`); `require_auth`
   checks the Bearer key or the `aya_session` cookie.
2. `RouterClient` POSTs the messages directly to the single 9Router endpoint
   (`ENDPOINT` + `MODEL_KEY`). `model_router.ModelRouter` only chooses which
   model id from `[models]` to send — no provider selection, combos or failover
   beyond one retry on the `fallback` role.
3. `_build_system_prompt_for_request()` injects persona prompts, the skill
   index, state, working memory, recent conversation and diary memories.
4. The reply is returned as-is (or streamed as raw SSE); upstream 429/5xx are
   passed through.
5. XML tool calls are executed (up to five rounds) and fed back.
6. The exchange enters recent context.

## Telegram flow

1. TDLib update → `AutoResponder.handle_update()`.
2. Control store checks allowlist, mute, group policy and owner commands.
3. Accepted messages are batched for a short quiet window.
4. The batch is posted to `/v1/chat/completions` with
   `source="telegram"` and `context_id="telegram:<chat_id>"`.
5. The reply is sent as the user account with human typing delays and a
   threaded reply.
6. Proactive messages are polled from `/proactive/poll?channel=tg` and
   reported back to `/proactive/result`.

## Memory flow

- **Working memory**: tasks, goals, context → `data/working/working_memory.json`
- **Diary**: Markdown long-term memory → `data/diary/`
- **Embeddings**: `gemini/gemini-embedding-2-preview` via `/v1/embeddings`,
  one shared provider instance per process (`get_default_embedding_provider()`)
- **Vectors**: Qdrant collections `aya_diary` and `aya_media`, or `data/vector/`
  local fallback
- **State**: emotions/physical state → `data/working/state.json`
- **Telegram control**: `data/telegram_control.json`
- **Media catalog**: `data/media_vault/media.db` + the `aya_media` collection

## Docker runtime

- `Dockerfile` — Python 3.11 slim image with `tdjson`; runs `python main.py`.
- `docker-compose.yml` — `aya` (API + Telegram) and `qdrant` services.
- `.dockerignore` — keeps `.env`, `.venv`, `data/`, `sessions/` out of the image.
- `.env` is mounted at runtime via `env_file`; router URLs are overridden with
  `host.docker.internal` through `DOCKER_ENDPOINT` / `DOCKER_EMBEDDING_ENDPOINT`.
- `data/` and `sessions/` are bind mounts: diary, vectors and TDLib session
  persist across container rebuilds.
- One-time Telegram login: `docker compose run --rm aya python -m aya.telegram`.

## Persistence pattern

- Config: `ConfigManager.save()` → `config.toml`
- JSON state: temp-file replace + `RLock()`
- Diary: one Markdown file per entry, temp-file replace
- Vector index: temp-file replace; Qdrant points keyed by UUIDv5
