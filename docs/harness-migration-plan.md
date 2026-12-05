# Aya Harness — Audit and Migration Plan

Стан на: 2026-11-22. Рішення власника зафіксовані у цьому документі.
Міграція не починається, поки цей план не підтверджено.

---

## 1. Мета

Замінити OpenCode/ToolPack на власний окремий `aya-harness` контейнер:

- `aya` (Python) — головний орхестратор: Telegram, memory, media, Qdrant,
  dashboard, owner control, permission dialogue.
- `aya-harness` (Rust) — незалежний execution engine: власна model loop,
  orchestrator, subagents, git, tools, skills/plugins, MCP, transcript, audit,
  web UI + mini-API.
- Harness не імпортує Python-модулі Aya. Aya спілкується з ним лише через
  стабільний версійований HTTP API.
- Стара реалізація не видаляється, поки нова не пройде тести.

---

## 2. Аудит поточного стану

### 2.1 Docker-стек

Сервіси в `docker-compose.yml`:

| Сервіс | Образ | Призначення |
|---|---|---|
| `qdrant` | `qdrant/qdrant:latest` | векторна пам'ять |
| `sandbox` | `aya-sandbox:latest` | ізольований exec/file |
| `router` | `aya-tools:latest` | 9Router |
| `opencode` | `aya-tools:latest` | OpenCode serve, порт 28894 |
| `aya` | `aya-aya` | Python API + Telegram |

`opencode` — це `opencode serve` з `@opencode/cli`, змонтований `.:/workspace`.
`aya` має `TOOLPACK_URL`/`TOOLPACK_PASSWORD` і `depends_on: opencode`.

### 2.2 Посилання на OpenCode/ToolPack

- `docker-compose.yml`: сервіс `opencode`, `TOOLPACK_*`, `depends_on`.
- `docker/Dockerfile.tools`: `npm install -g @opencode/cli 9router better-sqlite3`.
- `.env.example`: `TOOLPACK_URL`, `TOOLPACK_USERNAME`, `TOOLPACK_PASSWORD`,
  `TOOLPACK_API_KEY`, коментарі OpenCode.
- `README.md`: feature «Tool pack SDK», setup-секція OpenCode, `TOOLPACK_*`.
- `docs/how_it_works.md`: секція 6b «Tool pack SDK port».
- `.agent/STRUCTURE.md`: `toolpack/`.
- `aya/toolpack/`: `client.py`, `errors.py`, `__init__.py` — повний Python-клієнт.
- `tests/test_toolpack_sdk.py`: 3 тести старого клієнта.
- `aya/api/dashboard.py`: `/tool` вже перемкнений на `aya.harness.run_harness`.
- `aya/tools/runtime.py`: `AgentTask` замість `ToolPackTask`; старого імені нема,
  але аліаси `toolpack`/`tool_pack` мапляться на `agent_task`.
- `aya/tools/tools.md`, `aya/prompts/mind.md`: оновлені на `agent_task`.

### 2.3 Поточна проміжна реалізація

- `aya/harness.py` — in-process Python harness: executor loop + audit loop.
  Це тимчасовий fallback/прототип, не фінальний Rust harness.
- `AgentTask` викликає `run_harness()`.
- Старий `aya/toolpack/` лишився, але вже не використовується новим `agent_task`.

### 2.4 Залежності, які harness має замінити/повторити

- `aya/router_client.py` — 9Router OpenAI-compatible chat.
- `aya/model_router.py` — ролі `big/small/code/vision/fallback`.
- `aya/api/helpers.py::_execute_tool_calls` — виконання XML-тулів.
- `aya/api/shared.py::parse_tool_calls` — парсер XML tool calls.
- `aya/tools/runtime.py` — реєстр тулів, `ToolResult`, `ToolRegistry`.
- `aya/sandbox.py` — HTTP `/action`: list/read/write/delete/exec/read_binary.
- `aya/api/auth.py` — Bearer/cookie auth; для harness API потрібен окремий token.
- `aya/api/dashboard.py` — `/tool`, `/plan` додати.
- `aya/api/gui.py` — стиль UI, як орієнтир для harness UI.

### 2.5 Модельний шар

- `config.toml [models]`: `big=codex`, `small=gemini-3.5-flash-lite`,
  `code=mistral/codestral-latest`, `vision=...`, `fallback=codex`.
- `ModelRouter` вибирає модель за роллю/задачею, фолбек на 429/5xx.
- `/v1/models` віддає локальний каталог ролей + віддалені моделі з 9Router.
- Harness мусить кликати той самий `router:20128`, без власного provider layer.

### 2.6 Sandbox

- `POST /action` з `action` + `arguments`.
- Actions: `list`, `read`, `write`, `delete`, `exec`, `read_binary`.
- `exec` фільтрує env; зараз `PLAYWRIGHT_BROWSERS_PATH` доданий у whitelist.
- Таймаут exec капований 60s на рівні сервера.
- Repo змонтований `.:/repo:ro` у sandbox; `data/aya_env` — `/sandbox`.
- Для harness: repo rw буде в самому harness; sandbox залишається для
  небезпечного exec/опційно.

### 2.7 Тестовий baseline

Запущено `python -m pytest -q`:

- 147 тестів, 144 проходять, 3 падають.
- Причини:
  1. `tests/test_media.py::test_bare_tool_calls_are_parsed` — очікує `tool_pack`,
     фактично `agent_task`.
  2. `tests/test_media.py::test_tools_are_registered` — очікує `tool_pack` у registry.
  3. `tests/test_prompt_tools.py::test_system_prompt_is_compact_and_skips_tool_docs_on_ping`
     — owner prompt 12684 > 12500.
- `tools.md` зараз 17558 символів; owner-filtered 8159.
- Ці 3 фейли — наслідок проміжного переходу на `agent_task`, не старого коду.

### 2.8 Оточення

- Rust: `cargo 1.95.0`, `rustc 1.95.0`.
- Docker: `29.9.2`, Compose `v5.6.1`.
- Python: 3.11.

---

## 3. Цільова архітектура

```
aya (Python, main, mother of all)
 ├── qdrant
 ├── router (9Router)
 ├── harness (Rust, owner-only, repo rw)
 │    ├── orchestrator: planner/researcher/executor/specialists/auditor/critic
 │    ├── own model loop over 9Router
 │    ├── own git engine
 │    ├── skills/plugins loader
 │    ├── MCP client (stdio/SSE/HTTP)
 │    ├── tool registry
 │    ├── permission client → Aya
 │    ├── transcript store (SQLite)
 │    └── web UI + mini-API + SSE
 ├── sandbox (Python, optional exec)
 ├── media / memory / telegram (Python)
 └── dashboard
```

### 3.1 Ролі доступу

- **public agent** — тільки sandbox, без credentials, без PC.
- **private agent** — user PC + credentials, тільки з user allow.
- PC access і credentials access — **окремі capabilities**:
  - `pc_access`: читання/запис файлів на PC, запуск команд.
  - `credentials_access`: читання/підстановка secret refs.
  - Наявність credentials не дає PC access. PC allow не дає credentials.

### 3.2 Дозволи

- Harness ніколи не самоапрувить.
- Дозвіл просить у Aya: `permission_required` з `run_id`, `permission_id`,
  `tool`, `args`, `scope`, `reason`.
- Aya діє як людина:
  - auto-allow за policy (config + memory);
  - запитати в Telegram діалогом (без кнопок);
  - дозволити раз / на сесію / назавжди;
  - заборонити;
  - **break instant** або **break after step**.
- PC allow: `once` або `session`.
- Policy: `config.toml [harness.policy]` + memory/diary, exact memory > config >
  default ask.

### 3.3 Credentials

- OS keychain пріоритетно; secure file fallback; Docker — read-only secrets mount
  або env refs.
- Auto-import зі стандартних каталогів: `.env`, `~/.aws/credentials`,
  `~/.config/gcloud`, `~/.ssh`, `~/.netrc`, `~/.docker/config.json`,
  `~/.azure`, `~/.kube/config`, `~/.config/gh/hosts.yml`, `~/.npmrc`,
  `~/.pypirc`.
- Тільки main `aya` читає сирі значення.
- Harness отримує scoped token/reference на час запиту.
- Ніколи не логується, не їде в transcript/audit/memory/config.

### 3.4 Git

- Власний Rust `GitEngine`, адаптований під harness.
- `git2` для читання: `status`, `diff`, `log`, `show`, `blame`, `branch`,
  `ls-files`, `rev-parse`.
- CLI для писаного: `commit`, `checkout`, `branch`, `apply`, `reset`.
- Патчі через `file_edit`/`file_create`.
- Запис — owner, bypass sandbox; `reset --force`/`checkout` — підтвердження.
- Host `~/.gitconfig` + SSH agent auto, якщо налаштовано.
- Кожен git-крок у transcript: command, stdout, stderr, exit code, duration.

### 3.5 Skills/plugins

- Own loader, сумісний з Claude/ChatGPT:
  - Claude: `.claude-plugin/plugin.json`, `SKILL.md`, commands, agents.
  - ChatGPT: `ai-plugin.json`, `openapi.yaml`, `.well-known`.
- Skill: `SKILL.md` + frontmatter `name`, `description`, `allowed-tools`.
- Registry: `list_skills`, `load_skill`, `resolve_tools`.
- Підстановка в system prompt субагента за збігом задачі.

### 3.6 MCP

- Усі типи: `stdio`, `SSE`, `streamable HTTP`.
- Auto-discovery конфігів: `~/.claude.json`, `claude_desktop_config.json`,
  `.mcp.json`, `.cursor/mcp.json`, `.claude/settings.json`.
- OAuth / API key / headers — тільки через main credential vault.
- Tools: `mcp__<server>__<tool>`.

### 3.7 Subagents

- Паралельно одразу:
  - `Planner` + `Researcher` на старті.
  - `Executor` + specialists (frontend/backend/qa/docs) паралельно.
  - `Auditor` + `Critic` після виконання.
- Кожен: своя model role, tool allowlist, step budget, timeout.
- Спільний blackboard/transcript.
- Детермінований лічильник: `tool_counts`, `failed_calls`, `steps`, `duration`.
- Auditor: `plan_adherence`, `bad`, `missing_verification`, `score`.
- Critic: `risks`, `unsafe_changes`, `missing_tests`.

### 3.8 Storage, lifecycle, recovery

- Storage: SQLite у harness-контейнері, volume `./data/harness:/harness/data`.
- Таблиці: `runs`, `events`, `messages`, `tool_calls`, `permissions`, `audit`.
- API version: `/v1/harness/...`, header `Harness-Api-Version`.
- Resumable runs: стан персиститься після кожного кроку; після restart можна
  продовжити run або перечитати transcript.
- Graceful shutdown: SIGTERM → зупинити прийом нових кроків, завершити поточний
  tool step, зберегти стан, закрити MCP, відмінити таймери.
- Break: `instant` — kill task; `after_step` — завершити крок, потім стоп.

### 3.9 Web UI + mini-API

- Rust + Axum API; статичний SPA окремим шаром, щоб UI розвивався незалежно.
- REST для команд/запитів/approvals; SSE для real-time; polling — fallback.
- Harness — джерело правди; Aya синхронізується через API/SSE.
- Aya dashboard прокси/embed або окрема вкладка.
- UI: runs, live transcript, agent tree, tool calls, git diff, file viewer,
  permission ask/allow/deny/break, audit/critic, masked credentials.

---

## 4. стабільний API (контракт v1)

```http
POST /v1/harness/runs
Authorization: Bearer <AYA_HARNESS_TOKEN>
{
  "task": "fix the failing test",
  "plan": "optional approved plan",
  "model": "optional model override",
  "agents": [{"name": "executor", "access": "public|private"}],
  "budgets": {"max_steps": 24, "timeout_s": 600},
  "metadata": {"source": "telegram:7987358570"}
}
→ {"run_id": "run_...", "status": "running"}

GET  /v1/harness/runs/{run_id}
→ {"status": "running|waiting_permission|done|broken", "transcript": [...], "audit": {...}}

GET  /v1/harness/runs/{run_id}/events   (SSE)
POST /v1/harness/runs/{run_id}/decision
{"permission_id": "...", "decision": "allow|deny|break", "scope": "once|session"}
POST /v1/harness/runs/{run_id}/break
{"mode": "instant|after_step"}
POST /v1/harness/plan
{"task": "..."} → {"plan": {...}, "plan_id": "..."}
GET  /v1/harness/agents | /tools | /skills | /plugins | /permissions
GET  /health
```

Callback в Aya:

```http
POST {AYA_URL}/v1/harness/callback
X-Harness-Signature: <hmac>
{"run_id": "...", "permission_id": "...", "tool": "...", "args": {...},
 "scope": "pc_write|credentials|git_write|...", "reason": "..."}
```

Aya відповідає `{"decision": "allow|deny|break", "scope": "once|session|always"}`.

---

## 5. Міграційні етапи з гейтами

> **Стан на 2026-11-22:** етапи 0–6 прийнято; Етап 8 (Web UI + SSE) реалізовано.
> Harness ніколи не самоапрувляє: дія, якої не покриває статична `ToolPolicy`,
> ставить run у `waiting_permission` і кличе Aya HMAC-підписаним callback
> (timestamp.nonce.body, constant-time, replay-nonce, rate limit). Aya вирішує
> exact-пам'яттю > config > Telegram-діалог; timeout/помилка callback —
> консервативний deny. Break: `instant` (скасування run) і `after_step`
> (зупинка на межі кроків). Capabilities `pc` / `credentials` / `network`
> незалежні, гранти `once` / `session` / `always`. Гейт етапу 6 закрито:
> Rust — 77 тестів зелених, Python — 47 тестів зелених; live E2E дозволу
> (harness → Aya → рішення власника → allow → виконання) і live E2E break
> (`instant` → `cancelled`) пройдено. Деталі — `harness/API.md`.
>
> Етап 8: SPA на React + TS + Vite (`harness/web`) у форматі coding-agent чату
> (Markdown, картки інструментів, інспектор Git/Подій/Агентів, одноклікові
> дозволи `Allow once / session / always / Deny / Break` + sticky dock),
> multi-turn діалог (`POST /api/runs/{id}/messages`), user-controlled дозволи
> в Web UI (`permission_mode: "user"`, без Aya callback) та `harness_chat` у
> Aya для читання/запису/керування чатами. Rust — 97 тестів, Python — 72
> harness-тести; live E2E у браузері (клік `Allow once` → `shell_exec` → `done`
> + запис від Aya в чат) пройдено.
>
> Етап 4 (раніше): 30 Rust-тестів, 169 Python-тестів, live e2e через 9Router
> (AgentTask → HTTP → Executor → 9Router → `file_read` → результат в SQLite).
> Етап 5 (раніше): multi-agent orchestrator, worktree-ізоляція, blackboard,
> audit/critic/rework; Rust 65 тестів зелених, live E2E + recovery OK.

### Етап 0 — Аудит (цей документ)
- Гейт: план підтверджено.

### Етап 1 — Стабілізувати baseline
- Оновити `tests/test_media.py` під `agent_task`.
- Підрізати `tools.md` так, щоб owner prompt < 12500.
- Не видаляти `aya/toolpack/` і `tests/test_toolpack_sdk.py`.
- Гейт: `python -m pytest -q` зелений.

### Етап 2 — Контракт API
- OpenAPI/JSON schema для v1 harness API.
- Mock Rustабо Python mock server для тестів Aya.
- Гейт: contract tests зелені.

### Етап 3 — Rust harness skeleton
- `harness/` Rust crate, `Dockerfile.harness.rust`, compose-сервіс.
- Config, lifecycle, `/health`, storage, router client, repo mount, sandbox client.
- Гейт: контейнер білдиться, `/health` відповідає, smoke task без тулів.

### Етап 4 — Executor loop
- Own model loop, XML tool parser, tool registry, file/git/web tools, transcript.
- Гейт: offline fake-model tests + live task у контейнері.

### Етап 5 — Orchestrator + subagents
- Planner/Researcher/Executor/Auditor/Critic, parallel scheduler, blackboard.
- Гейт: parallel test, counts/audit JSON.

### Етап 6 — Permissions
- Callback в Aya, policy config+memory, dialogue, break modes, PC allow.
- Гейт: permission tests, harness не самоапрувляє.

### Етап 7 — Skills/plugins + MCP + credentials
- Loader, MCP client, credential vault в main.
- Гейт: Claude/ChatGPT skill завантажується, MCP конектиться.

### Етап 8 — Web UI + SSE
- SPA, REST, SSE, polling fallback.
- Гейт: UI живий, події йдуть.

### Етап 9 — Aya integration
- `HarnessClient`, `AgentTask` → HTTP, `/plan`, dashboard.
- Гейт: end-to-end task через Aya → harness → audit.

### Етап 10 — Прибирання старого
- Видалити `aya/toolpack/`, `tests/test_toolpack_sdk.py`, opencode compose,
  `TOOLPACK_*`, npm `@opencode/cli`, docs/README секції.
- Гейт: нуль посилань, тести зелені.

### Етап 11 — Recovery
- Resumable sessions, graceful shutdown, restart tests.
- Гейт: kill/restart без втрати run.

### Етап 12 — Acceptance
- Live task, repo rw, git status/diff/log, audit counts, `/plan`, UI.
- Гейт: власник приймає.

---

## 6. Тестовий план

- Unit: git parser, XML tool parser, plan/audit JSON, permission state machine.
- Integration: mock 9Router, mock sandbox, mock MCP, mock Aya callback.
- Contract: harness API schema.
- E2E: Aya → harness → repo change → audit → Telegram owner.
- Recovery: SIGTERM mid-run, restart, resume.
- Security: credentials не в transcript/audit/logs; harness без секретів.
- UI: SSE live, polling fallback, permission actions.

---

## 7. Rollback

- Поки Етап 10 не завершено, стара `aya/toolpack/` + opencode залишені.
- Флаг у `config.toml` для вибору fallback: `harness.backend = "rust|python|opencode"`.
- Етапи 1–9 не видаляють старе; видалення тільки на Етапі 10 після зелених тестів.

---

## 8. Відкриті питання

1. MCP: список серверів за замовчуванням, чи auto-discovery з усіх конфігів?
2. Skills/plugins: кореневі каталоги — `.agent/`, `aya/skills/`, `plugins/`, `~/.claude`?
3. Git write: exact confirmation для `commit`/`checkout`/`apply`/`reset`?
4. UI SPA: vanilla JS, React, Leptos? З урахуванням незалежного розвитку.
5. Storage: SQLite достатньо, чи потрібен Postgres?
6. Callback auth: HMAC чи mTLS?

---

## 9. Поточні ризики

- Rust harness — великий обсяг; потрібен реальний білд, не один крок.
- Прямий rw репо + bypass sandbox — owner-only, інакше небезпечно.
- Паралельні агенти можуть конфлікувати у файлах → blackboard + черга/lock на файл.
- Credential auto-import — не логувати, не секретити в harness.
- Prompt budget — `tools.md` має лишитися компактним.
- Проміжні 3 фейли — виправити на Етапі 1.
