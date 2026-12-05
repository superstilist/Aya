# Aya

Aya is a persistent AI companion server with an OpenAI-compatible API and a
Telegram **user-account** client. A diary, working memory, emotional state and
a proactive loop live server-side; clients only talk HTTP.

## Features

- **One native provider** — chat goes straight to the single 9Router OpenAI-compatible
  API (`ENDPOINT` + `MODEL_KEY` in `.env`). No provider registry, combos or quotas.
  The `[models]` section only picks which model id to send per turn
  (`big` / `small` / `code` / `vision` / `fallback`), with one retry on
  `fallback` for 429/5xx.
- **Standalone Rust coding agent (`harness/`)** — independent `aya-harness` service
  with native tools (`glob`, `grep`, `file_read`, `file_write`, `file_edit`, `shell_exec`,
  `sandbox`, `git_*`, `web_search`/`web_fetch`, `skill`, `mcp__*`, `credentials`),
  multi-agent orchestration, SQLite persistence/recovery, and a full IDE web UI at
  `http://127.0.0.1:8091/` (file explorer, streaming terminal, diff accept/reject,
  permissions/grants). Exposed to Aya via `agent_task` / `harness_chat` and `/tool`.
- **Media processing** — `aya/media/` handles local images, GIFs, static/animated/video
  stickers (Lottie `.tgs` is pre-rendered with `rlottie` before the vision call), audio/voice (faster-whisper) and video
  (ffprobe/ffmpeg). Telegram attachments are downloaded and summarized automatically; also available as the
  `media_process` tool and `/media <path>` CLI command.
- **Skills** — `aya/skills/<name>/SKILL.md` holds instructions and an optional
  list of tools it provides. The prompt carries a compact index; full bodies and
  tool schemas load lazily through the `skill` tool. A skill may ship Python
  scripts under `tools/` that run in a subprocess and talk back through
  `aya_sdk` (see `aya_sdk/`), with capabilities checked per call by the
  `/v1/sdk/*` broker.
- **OpenAI-compatible inference** — `POST /v1/chat/completions` and a streaming variant.
- **Semantic long-term memory** — diary entries are Markdown files under
  `data/diary/`, indexed with `gemini/gemini-embedding-2-preview` and stored in
  Qdrant. If Qdrant is unreachable, a persistent local vector store keeps
  semantic search working.
- **Hybrid retrieval** — cosine similarity, lexical overlap, confidence,
  recency and usage are combined when memories are selected for the prompt.
- **Sleep consolidation** — `/memory/sleep` merges near-duplicate entries,
  prunes stale ones and resolves contradictions.
- **Working memory and state** — tasks, goals, nickname, location, emotions and
  physical state persist across restarts.
- **Proactive loop** — Aya can reflect, act and message the owner on Telegram
  when idle.
- **Telegram owner controls** — allowlist, mute, group policy, proactive
  toggle, diary commands and status, all changeable at runtime.
- **Telegram voice calls** - Aya answers, declines, dials any allowed contact
  and hangs up on her own. Calls run through Gemini Live with her full context
  (persona, state, working memory, relationship, diary, other chats, past
  calls); every spoken turn is saved to `data/telegram_calls.json`, mirrored
  into the chat store and written to the diary, so she remembers the call.
- **Contact cards** - each person has a dedicated record in
  `data/telegram_contacts.json` with aliases, relationship state and message/call
  counters, so a spoken nickname ("Саша", "креветка") resolves to the right
  person across Latin and Cyrillic spellings.
- **Media library** - `video_download` pulls video or audio from YouTube,
  TikTok, X, Vimeo and anything else yt-dlp supports; `media_inventory` lists
  every image, video, GIF, sticker and audio file Aya owns.

## Memory windows

Every request gets three layers of context:

- **Current memory** — the last **30** messages from the current chat/context,
  sent to the provider as normal `messages` history (not JSON in the system
  prompt). Messages older than `AYA_CURRENT_MEMORY_HOURS` (default **1 hour**)
  are dropped. The store keeps up to 100.
- **Media notes** — up to 12 recent image/voice/video/GIF/sticker descriptions,
  kept separately so old attachments survive the 100-message window.
- **Long-term** — diary entries retrieved by `gemini/gemini-embedding-2-preview`
  embeddings from Qdrant (unlimited stored entries, the top **3** scoring ones
  injected, capped at 1 800 characters per turn).

## Setup — Docker (recommended)

Requires Docker Desktop running. The stack runs:
- `aya` (`http://127.0.0.1:8081`) — core API, memory, media pipeline, Web CLI, 9Router proxy (`/router`)
- `aya-telegram` (`8083`, internal) — isolated TDLib user-account client & voice calls
- `router` (`20128`, internal) — 9Router OpenAI-compatible model gateway (`data/9router/`)
- `harness` (`http://127.0.0.1:8091`) — standalone Rust coding agent + Web IDE UI
- `sandbox` (`8090`, internal) — isolated scratch execution container
- `qdrant` (`http://127.0.0.1:6333`) — vector store for diary memory (`data/qdrant/`)

All Aya state lives in `data/` and `sessions/` on the host (both gitignored), so it survives rebuilds.

### 1. Configure `.env` and `config.toml`

```bash
cp .env.example .env            # Windows cmd: copy .env.example .env
```

Edit `.env` (never committed to git) and fill in your secrets:
- `API_KEY` — shared bearer/UI auth secret for Aya (`aya_chat`, desktop client, Web CLI)
- `MODEL_KEY` — default model id (e.g. `oc/mimo-v2.6-flash-free` or any route in 9Router)
- `API_ID`, `API_HASH`, `PHONE` — Telegram application credentials from <https://my.telegram.org> and your phone in international format
- Optional internal service tokens (recommended if exposing ports): `AYA_HARNESS_TOKEN`, `AYA_HARNESS_CALLBACK_SECRET`, `AYA_SANDBOX_TOKEN`, `AYA_TELEGRAM_TOKEN`, `AYA_HOST_BRIDGE_TOKEN`

In `config.toml`, set `[telegram] owner_id` to your numeric Telegram user ID (you can also check it after login with `/whoami`).

### 2. Telegram login & start stack

```bash
docker compose run --rm aya-telegram python -m aya.telegram   # ONE-TIME interactive login
docker compose up -d --build
```

The one-time login asks for the Telegram code (and 2FA password if set) and
stores the session in `sessions/telegram_user`. Later starts need no prompts.
If logs show `Telegram login code:`, open `http://127.0.0.1:8081/` and run
`/tgcode <code>` in the web CLI (use `/tgpass <password>` if 2FA is asked).

### 3. Add provider API keys in 9Router

Open `http://127.0.0.1:8081/router` and add your upstream LLM provider keys/OAuth connections.
The `router` service keeps its own database in `data/9router/`, independent from any host 9Router install, and Aya reads its active key automatically in Compose. Custom provider endpoints that point at a host service must use `host.docker.internal`.

### Service URLs & commands

- API & Web CLI: `http://127.0.0.1:8081`
- Coding Agent IDE UI: `http://127.0.0.1:8091`
- 9Router dashboard: `http://127.0.0.1:8081/router`
- Qdrant: `http://127.0.0.1:6333`
- Logs: `docker compose logs -f aya` (`aya-telegram`, `harness`, `router`)
- Stop: `docker compose down`

The container reads `.env` at runtime (it is never copied into the image).
Inside Compose, Aya reaches 9Router at `http://router:20128/v1`; override
`DOCKER_ENDPOINT` / `DOCKER_EMBEDDING_ENDPOINT` in `.env` only if the router
moves. `AYA_SERVER_HOST=0.0.0.0` is required inside Docker so the published
port works; native runs ignore it.

## Optional host components

- **Host Browser Bridge (`host_bridge.py`)** — runs Camoufox on your host PC so Aya has an isolated visible browser without touching your personal Chrome/Edge profile. Set `AYA_HOST_BRIDGE_TOKEN` in `.env` and run `start_host_bridge.bat` (Windows) or `python host_bridge.py`.
- **Desktop Client (`desktop/`)** — native Slint UI (`cargo run --manifest-path desktop/Cargo.toml`). Reads `AYA_API_URL`, `API_KEY`, and `AYA_HARNESS_URL` from `.env`.
- **Voice / TTS / Transcription / Image-Gen** — optional OpenAI/Gemini-compatible endpoint configured via `VOICE_ENDPOINT` / `DOCKER_VOICE_ENDPOINT` (default port `2048`) and `VOICE_API_KEY` in `.env`.

## Setup — native Python (alternative)

```bash
python -m venv .venv
.venv\Scripts\activate          # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # fill ENDPOINT / API_KEY / MODEL_KEY (+ Telegram)

docker compose up -d qdrant     # optional; local vector store works without it
python main.py
```

Defaults: API at `http://127.0.0.1:8081`, diary at `data/diary/`, vector state
at `data/vector/`.

### Configuration

`.env` is the only place that configures the model provider:

```env
ENDPOINT=http://localhost:20128/v1
API_KEY=...
MODEL_KEY=oc/mimo-v2.6-flash-free
```

There is exactly one provider (`9router`) and one chat model. `MODEL_KEY` is what
`/v1/models` reports and what every chat request uses; `model` in the request
body is accepted for OpenAI compatibility but does not switch providers.

`aya-harness` handles autonomous code and agentic tasks on `/repo` while Aya
retains owner identity, Telegram, memory, and secrets:

```env
AYA_HARNESS_URL=http://aya-harness:8091
AYA_HARNESS_TOKEN=
AYA_HARNESS_PERMISSIONS_ENABLED=false
AYA_HARNESS_CALLBACK_SECRET=
AYA_SANDBOX_URL=http://sandbox:8090
```
Optional embedding and Qdrant overrides:

```env
EMBEDDING_ENDPOINT=
EMBEDDING_MODEL=gemini/gemini-embedding-2-preview
EMBEDDING_API_KEY=
QDRANT_URL=http://localhost:6333
QDRANT_COLLECTION=aya_diary
QDRANT_API_KEY=
```

`config.toml` holds server, proactive, memory and Telegram settings. The
`[memory]` section configures Qdrant and embeddings; empty values fall back to
`.env`. There are no provider, combo, inference-routing or quota sections.

### Telegram

`main.py` starts the TDLib user client and the API server together. The owner
is the phone account in `PHONE`. In Saved Messages or a private chat with the
owner, these commands are handled locally and never reach the model:

```
/help                     this message
/status                   runtime status and vector index health
/whoami                   your Telegram ids
/mute [minutes]           stop replying (default 60)
/unmute                   resume replies
/auto on|off              auto-reply to incoming messages
/proactive on|off         proactive messages
/groups on|off            answer in groups
/allow <id|@username>     restrict DMs to this person (strict mode)
/allow all                open DMs to everyone
/deny <id|@username>      remove from the allowlist
/allowlist                show the allowlist and current mode
/call <@user|id|owner>    call somebody with Aya's voice
/hangup [user_id]         end the current call
/calls                    list active calls
/diary <query>            search the diary
/forget <entry_id>        delete a diary entry
```

Runtime control state is stored in `data/telegram_control.json` and shared by
the Telegram process and the API process.

### Voice calls

Aya handles Telegram 1-on-1 calls herself (`aya/telegram/call_bridge.py`):

- **Incoming** — she asks the brain `yes`/`no` and answers or declines, gated by
  the allowlist, mute and sleep state.
- **Outgoing** — she can dial anyone in her contacts:
  `telegram_call` `op=start` `target=@username|chat_id|owner`, or by saying
  "call me" in chat. A bare first name is often shared, so when several people
  match Aya decides herself, weighing her own memory of each (closeness, trust,
  familiarity, message count) and says who she picked. An explicit `@username`
  is always obeyed exactly.
- **Hanging up** — `telegram_call` `op=discard` `target=<the person>` (no raw
  `call_id` needed; the single active call is used when no target is given),
  "hang up" in chat, or the `end_call` voice tool mid-call.
- **Calling somebody else mid-call** — the `call_contact` voice tool. The dial
  is queued so it survives the old call's teardown.
- **Refused calls** — a `403` (blocked, privacy restricted) is recorded and not
  retried for 24h; Aya says so instead of redialing.
- **Memory** — the live session gets Aya's full context (persona, state,
  working memory, relationship, diary, other chats and previous calls). Gemini
  Live streams transcription as deltas, so they are merged into whole turns
  before anything is stored. Each call leaves **one** recap message in the chat
  (not one per turn, which used to evict the real conversation), the full
  transcript goes to `data/telegram_calls.json`, and a diary entry is written.
  Use `op=status` to list active calls.

Gemini Live needs tool support for `end_call`/`call_contact`; when the router
does not accept the `tools` field the call still works, Aya just hangs up via
chat or the owner instead.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/v1/chat/completions` | Chat inference |
| POST | `/v1/chat/completions/stream` | Streaming inference |
| GET | `/health`, `/info`, `/` | Status and dashboard |
| GET/POST | `/memory/diary` | List / create diary entries |
| GET | `/memory/diary/search?q=...` | Hybrid memory search |
| DELETE | `/memory/diary/{entry_id}` | Delete an entry and its vector |
| GET | `/memory/vector/status` | Index backend, provider, counts |
| POST | `/memory/vector/rebuild` | Re-embed every diary entry |
| POST | `/memory/sleep` | Run consolidation |
| GET/PUT | `/memory/working`, `/state` | Working memory and emotional state |
| GET | `/v1/models` | The single 9Router model |
| POST | `/dashboard/command` | Run one CLI command from the dashboard |
| GET/PUT | `/settings/system_prompt` | Persona prompt |

## Web CLI

`http://127.0.0.1:8081/` in a browser is a **black-and-white CLI**, not a GUI:
the ASCII status block plus a single `aya>` command line. Type `/help` to see
all commands. Examples:

```
/model oc/mimo-v2.6-flash-free
/endpoint http://host.docker.internal:20128/v1
/key <secret>                (never displayed again)
/mute 30
/proactive off
/allow @friend
/prompt                     show the current system prompt
/prompt set <text>          replace it (saves core.md)
/prompt reload              reload all prompt files from disk
/tool <task>            delegate code/agentic work to Aya Harness
/media <path>           process image/audio/video/voice locally
/tgcode 123456               paste the Telegram login code here
/tgpass <2fa password>       if Telegram asks for 2FA
```

`/tgcode` and `/tgpass` feed the running TDLib login thread, so a code can be
pasted straight from the dashboard — no need to attach to the container with
`docker compose run`. The command line has native browser autocomplete plus
**Tab** completion and a live hint line for matching commands. Model/endpoint/key and Telegram commands apply instantly;
`/embed` and `/qdrant` save to `.env` but need a restart or
`POST /memory/vector/rebuild`. API clients still get JSON from `/`; HTML is
only returned for `Accept: text/html`.

## Project layout

```
aya/
  api/            FastAPI factory, routes, prompt and service helpers
  core/           Config, state, working memory, info
  env_config.py   .env loading + 9Router settings
  router_client.py Native 9Router chat client (the only inference path)
  harness_client.py HTTP/SSE client for the standalone Rust coding-agent harness
  harness_permissions.py HMAC permission callback + credential bridge verification
  credentials.py  Owner credential vault (values never leave Aya)
  media/          Local image/audio/video/voice processing
  memory/
    diary/        Diary engine, storage, retriever, index, consolidation
    vector/       Embedding providers + Qdrant/local vector stores
  prompts/        Persona, diary and sleep prompts
  skills/         SKILL.md groups (core, harness, morning); each may ship tools/
  telegram/       TDLib client, auto-reply loop, control store, chat store
  tools/          Tool registry and runtime
aya_sdk/          Import surface for skill scripts (decorator + HTTP client)
desktop/          Native Slint desktop client (Rust)
docker/           Dockerfiles for harness, sandbox, telegram, and router
harness/          Standalone Rust coding agent + Web IDE UI
data/
  diary/          Markdown diary (source of truth)
  vector/         Derived vector index state (gitignored)
  working/        Working memory and state
tests/            Pytest suite
```

## Tests

```bash
python -m pytest
cargo test --manifest-path harness/Cargo.toml
```

The tests use deterministic hash embeddings and a temporary local vector
store, so they never call the network or Qdrant.

## Requirements

Python 3.11+, `fastapi`, `uvicorn`, `httpx`, `tdjson` (for Telegram),
`pytest` (development). See `requirements.txt`.
