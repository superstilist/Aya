# Aya — Agent Rules

## Project Overview
Aya is a persistent AI companion server with an OpenAI-compatible API (`POST /v1/chat/completions`), Telegram user-account client (text + Gemini Live voice calls), semantic long-term memory (Qdrant + `data/diary/`), working memory/state, proactive loop, and a standalone Rust coding agent (`harness/`).

## Architecture & Key Paths
- `aya/` — Python server, Telegram client, memory, skills loader, `aya/media/` (images, GIFs, `.tgs` stickers, audio/video).
- `harness/` — Standalone Rust coding agent (`aya-harness`) + IDE web UI (`127.0.0.1:8091`).
- `aya_sdk/` — Subprocess SDK for skill tools (`/v1/sdk/*` broker).
- `skills/` & `aya/skills/` — Skill definitions (`SKILL.md` + optional `tools/`).
- `data/` & `sessions/` — Persistent state, diary, contact cards, Telegram sessions.
- `config.toml`, `.env`, `docker-compose.yml` — Runtime configuration and Docker stack (Aya, 9Router, Harness, Sandbox, Qdrant).

## Coding & Style Rules
- Keep changes minimal and direct; avoid unnecessary abstractions or boilerplate.
- Preserve existing comments/docstrings unrelated to your changes.
- Python: follow existing project patterns in `aya/`.
- Rust: follow existing patterns in `harness/`.

## Safety & Boundaries
- **Never** commit or expose `.env`, `sessions/`, `data/`, API keys, or Telegram session files.
- **Never** delete or overwrite `data/` or `sessions/` without explicit user confirmation.
- Check whether a command targets the host or Docker container before running.

## Testing & Commands
- Python tests: `pytest` (configured via `pytest.ini`, tests in `tests/`).
- Rust harness tests: `cargo test` inside `harness/`.
- Docker stack: `docker compose up -d` / `docker compose logs -f aya`.
- Host bridge: `start_host_bridge.bat` / `host_bridge.py`.
