# Aya Harness API v1

Стан: етап 5 (multi-agent orchestrator + blackboard + audit/critic + worktrees).
Контракт зафіксовано до інтеграції. Сервіс незалежний від Python Aya.
Всі виклики — HTTP JSON.

- Base URL: `http://aya-harness:8091`
- Auth: `Authorization: Bearer <AYA_HARNESS_TOKEN>` для `/v1/harness/*`.
- `/health` і `/v1/harness/health` — публічні.
- Content-Type: `application/json`.
- Час: Unix epoch milliseconds.
- Клієнт — тільки main Aya. Harness не імпортує Aya Python modules.

## Конфігурація (env)

| Змінна | Значення за замовчуванням | Призначення |
|---|---|---|
| `AYA_HARNESS_HOST` / `AYA_HARNESS_PORT` | `0.0.0.0` / `8091` | HTTP listener |
| `AYA_HARNESS_TOKEN` | порожньо (auth off) | Bearer для `/v1/harness/*` |
| `AYA_HARNESS_DATA` | `/harness/data` | SQLite + checkpoints |
| `AYA_REPO_DIR` | `/repo` | Монтування репозиторію (rw) |
| `AYA_ROUTER_URL` | `http://router:20128/v1` | 9Router endpoint |
| `AYA_ROUTER_API_KEY` | порожньо | Ключ роутера (не логується) |
| `AYA_MODEL_BIG` / `AYA_MODEL_SMALL` / `AYA_MODEL_CODE` / `AYA_MODEL_VISION` / `AYA_MODEL_FALLBACK` | `codex` / `gemini-3.5-flash-lite` / `codex` / … / `codex` | Базові ролі моделей |
| `AYA_MODEL_PLANNER` / `AYA_MODEL_BRAINSTORMER` / `AYA_MODEL_RESEARCHER` / `AYA_MODEL_AUDITOR` / `AYA_MODEL_CRITIC` | `codex` / `codex` / `gemini-3.5-flash-lite` / `codex` / `codex` | Переопределення ролей |
| `AYA_HARNESS_MAX_STEPS` | `0` (`∞`) | Ліміт кроків (`0` = без ліміту, до завершення/зупинки/тайм-ауту) |
| `AYA_HARNESS_EXECUTOR_TIMEOUT_SECS` | `1800` | Тайм-аут Executor |
| `AYA_HARNESS_PLANNER_TIMEOUT_SECS` | `180` | Тайм-аут Planner/Brainstormer |
| `AYA_HARNESS_RESEARCHER_TIMEOUT_SECS` | `240` | Тайм-аут Researcher |
| `AYA_HARNESS_AUDITOR_TIMEOUT_SECS` | `240` | Тайм-аут Auditor |
| `AYA_HARNESS_CRITIC_TIMEOUT_SECS` | `180` | Тайм-аут Critic |
| `AYA_HARNESS_MAX_PARALLEL` | `3` | Ліміт паралельних задач |
| `AYA_HARNESS_MAX_REVIEW_CYCLES` | `2` | Ліміт rework-циклів |
| `AYA_HARNESS_MODEL_CONCURRENCY` | `2` | Ліміт паралельних викликів моделі |
| `AYA_HARNESS_ALLOW_NETWORK` | `false` | Мережеві інструменти (off by default) |
| `AYA_HARNESS_PERMISSIONS_ENABLED` | `false` | Пиати Aya перед дією, якої не дозволяє статична policy |
| `AYA_HARNESS_AYA_URL` | `http://aya:8081` | Базовий URL Aya для callback |
| `AYA_HARNESS_CALLBACK_SECRET` | `` | Спільний HMAC-секрет (timestamp.nonce.body) |
| `AYA_HARNESS_CALLBACK_SECRET_PREVIOUS` | `` | Попередній секрет під час ротації |
| `AYA_HARNESS_CALLBACK_TIMEOUT_SECS` | `300` | Тайм-аут одного callback-запиту |
| `AYA_HARNESS_CALLBACK_MAX_ATTEMPTS` | `2` | Спроби callback перед консервативним deny |
| `AYA_HARNESS_CALLBACK_RATE_PER_MIN` | `30` | Ліміт callback на хвилину |
| `AYA_HARNESS_WEB_DIR` | `web/dist` | Каталог зі збудованим web UI (або API-only) |
| `AYA_SANDBOX_URL` / `AYA_SANDBOX_TOKEN` | порожньо | URL і токен ізольованого sandbox-контейнера (або локальний `data/sandbox` fallback) |
| `AYA_HARNESS_EXT_DIR` | `/harness/ext` | Каталог розширень/бінарів (`/harness/ext/bin` у `PATH`) |

Жодна модель не захардкоджена в коді: ролі зіставляються через
`HarnessConfig::model_for_role`, а fallback — через `models.fallback`.

## Загальні схеми

### Run

```json
{
  "id": "run_018f...",
  "status": "created | running | waiting_permission | done | broken | cancelled",
  "task": "fix the failing test",
  "plan": null,
  "model": null,
  "agents": {},
  "budgets": {},
  "metadata": {},
  "result": null,
  "created_at": 1760000000000,
  "updated_at": 1760000000000
}
```

### Event

```json
{
  "id": 1,
  "run_id": "run_018f...",
  "seq": 1,
  "kind": "run.created",
  "payload": {"task": "fix the failing test", "status": "created"},
  "created_at": 1760000000000
}
```

## Endpoints

### `GET /health`

Публічний. Легкий health check для Docker.

```json
{
  "status": "ok",
  "version": "0.1.0",
  "storage": "ok",
  "auth": "enabled",
  "executor_ready": true,
  "repo": {"path": "/repo", "exists": true, "writable": true}
}
```

`executor_ready` = `true`, лише якщо storage відповідає, executor запущено,
вказано `AYA_ROUTER_URL` і налаштовано модель за замовчуванням. Інакше Aya
повинен іти на legacy fallback, не створюючи run.

### `GET /v1/harness/health`

Той самий payload, що `/health`.

### `GET /v1/harness/repo`

Статус змонтованого репозиторію.

```json
{"path": "/repo", "exists": true, "writable": true}
```

### `GET /v1/harness/models`

Ролі моделей + відповідь 9Router `/v1/models`.

```json
{
  "roles": {
    "big": "codex",
    "small": "gemini/gemini-3.5-flash-lite",
    "code": "mistral/codestral-latest",
    "vision": "gemini/gemini-3.5-flash-lite",
    "fallback": "codex"
  },
  "router": {"ok": true, "models": {"data": []}}
}
```

### `POST /v1/harness/runs`

Створює run зі статусом `created`. Виконання — пізніше.

```json
{
  "task": "fix the failing test",
  "plan": "optional approved plan",
  "model": "optional model override",
  "agents": [{"name": "executor", "access": "public"}],
  "budgets": {"max_steps": 24, "timeout_s": 600},
  "metadata": {"source": "telegram:7987358570"}
}
```

Відповідь `201`:

```json
{"run_id": "run_018f...", "status": "created"}
```

### `GET /v1/harness/runs`

Список runs, новіші першими, limit 100.

```json
{"runs": [/* Run */]}
```

### `GET /v1/harness/runs/{run_id}`

Один run. `404` якщо немає.

### `GET /v1/harness/runs/{run_id}/events`

Хронологічні події run.

```json
[{"id": 1, "run_id": "run_...", "seq": 1, "kind": "run.created", "payload": {}, "created_at": 1760000000000}]
```

### `POST /v1/harness/runs/{run_id}/start`

Запускає виконання run зі статусом `created`. Тіло необов'язкове:

```json
{
  "mode": "executor | orchestrator",
  "model": "codex",
  "max_steps": 12,
  "timeout_s": 300,
  "max_tokens": 200000,
  "policy": {
    "allow_write": true,
    "allow_shell": true,
    "allow_git_write": false,
    "allow_destructive_git": false,
    "allow_network": true
  }
}
```

- `mode: "executor"` (за замовчуванням) — один Executor loop, як у етапі 4.
- `mode: "orchestrator"` — повний multi-agent phase machine
  (`planning → researching → executing → auditing → reviewing → aggregating`).
  Параметри `model/max_steps/timeout_s/max_tokens/policy` в цьому режимі
  ігноруються: ролі мають власні профілі (див. `GET /models`).

Відповідь `202`:

```json
{"run_id": "run_018f...", "status": "running", "mode": "orchestrator"}
```

Повторний запуск або запуск не зі статусом `created` — `400`.
Невідомий `mode` — `400`.

### Retry і rate-limit

Кожен агент має до 5 спроб на транспорт/модельну помилку. Якщо роутер
повертає `429/503` з текстом `reset after Ns`, harness чекає `N+1` секунд
(обмежено 60 с); інакше — експоненційний backoff 1с/2с/4с/8с/16с. Постійні помилки
(наприклад, невалідний запит або детермінований збій задачі) відразу валять
агента, не витрачаючи спроби.

Якщо первинна модель ролі не відповіла після усіх спроб, harness робить один
fallback на `models.fallback` (`AYA_MODEL_FALLBACK`, за замовчуванням `codex`) —
окремо для кожної ролі, без хардкоду конкретних id. У записі `usage` фіксується
фактична модель, що відповіла.

Паралельні виклики моделі обмежені на рівні одного runtime
(`AYA_HARNESS_MODEL_CONCURRENCY`, за замовчуванням 2), щоб купа агентів не
вичерпувала rate-limit до спрацювання backoff. Інструменти при цьому виконуються
паралельно.

Інструменти викликаються як нативним протоколом, так і XML-діалектом
`<tool name="..."><args>{...}</args></tool>` (з поблажливим розбором
`<args {...}`). Однакові read-only виклики в межах одного повідомлення
виконуються один раз; write/shell — ніколи. Якщо модель видала `<tool>`-виклик,
який не парситься, агент отримує повідомлення про помилку формату і пробує ще
(максимум 2 рази), замість того щоб завершитись із невалідним «результатом».

### `GET /v1/harness/runs/{run_id}/messages` / `POST .../messages`

`GET` повертає всю історію діалогу:
```json
{"messages": [{"id": 1, "run_id": "run_...", "seq": 1, "role": "system", "content": "...", "created_at": 1}]}
```

`POST` додає повідомлення в існуючий `run` (`sender`: `"user"` | `"aya"`,
`trigger_agent`: `true` за замовчуванням). При `trigger_agent: true` запускає
наступний turn агента (`202 Accepted` або `409 Conflict`, якщо run активний);
при `trigger_agent: false` постить коментар у чат без запуску агента (`200 OK`).
Також підтримує `permission_mode`: `"user"` | `"aya"` (у режимі `"user"`
harness запитує дозволи напряму у користувача в чаті Web UI, без Aya callback):
```json
{"content": "Додай тест і запусти cargo test", "sender": "aya", "trigger_agent": true, "permission_mode": "user"}
```

### `GET /v1/harness/runs/{run_id}/tool_calls`

```json
{"tool_calls": [{"id": 1, "run_id": "run_...", "seq": 1, "tool": "file_read", "args": {}, "status": "ok", "result": "...", "error": null, "duration_ms": 3, "created_at": 1}]}
```

### `GET /v1/harness/runs/{run_id}/usage`

```json
{"usage": [{"id": 1, "run_id": "run_...", "seq": 1, "model": "codex", "prompt_tokens": 10, "completion_tokens": 4, "created_at": 1}]}
```

### `GET /v1/harness/runs/{run_id}/checkpoints`

```json
{"checkpoints": [{"id": 1, "run_id": "run_...", "seq": 1, "state": {"step": 1}, "created_at": 1}]}
```

### `GET /v1/harness/tools`

Реєстр інструментів executor: `[{"name", "description", "input_schema"}]`.

`web_search` працює з кількома джерелами: `exa` (9Router), `ddg`
(DuckDuckGo Lite), `wikipedia`, `arxiv`. За замовчуванням (`auto`) пробуються
exa → ddg → wikipedia, результати зливаються і дедуплікуються; джерело кожного
хіта вказане в тексті. Через `sources` можна вказати одне або кілька джерел
(`"ddg,wikipedia"`). Якщо всі джерела недоступні — повертається помилка зі
списком причин; частковий збій не ховає знайдені результати. `web_fetch`
прибирає HTML-розмітку і віддає читабельний текст.

### `GET /v1/harness/git/status` / `git/diff` / `git/log` / `git/branch`

Read-only Git Engine. Query-параметри: `staged`, `path`, `limit`.

```json
{"command": "git status --porcelain=v1 -b", "ok": true, "stdout": "...", "stderr": "", "code": 0, "checkpoint": null}
```

### `POST /v1/harness/runs/{run_id}/cancel`

Скасовує виконання. Для активного run executor перериває loop, пише
`result.error` і статус `cancelled`. Для run зі статусом `created` скасовує
його одразу. Відповідь `200`:

```json
{"run_id": "run_018f...", "status": "cancelled"}
```

### `GET /v1/harness/runs/{run_id}/permissions`

Список запитів на дозвіл для run. Відповідь `200`:

```json
{"permissions": [
  {"id": "perm_018f...", "run_id": "run_...", "agent_id": "executor_0f...",
   "task_id": "t1", "tool": "git_commit", "args": {"message": "x"},
   "capability": "pc", "scope": "once", "reason": "...",
   "status": "pending | allowed | denied", "decision": null,
   "error": null, "attempts": 0, "created_at": 1, "decided_at": null}
]}
```

`args` завжди проходить через `redact`: значення ключів з `token`, `secret`,
`password`, `api_key`, `credential` стають `[redacted]`.

### `GET /v1/harness/permissions?status=pending`

Список запитів у будь-якому run, за статусом.

### `POST /v1/harness/runs/{run_id}/decision`

Ліпше — `break` замість `deny` для негайної зупинки.

```json
{"permission_id": "perm_018f...", "decision": "allow", "scope": "session"}
```

`decision`: `allow | deny | break`. `scope` для `allow`: `once | session | always`
(замовчування `once`). `always` створює грант, `session` — пам'ять процесу.
Відповідь `200`: `{"permission": {...}}`.

### `POST /v1/harness/runs/{run_id}/break`

```json
{"mode": "after_step"}
```

`instant` (за замовчуванням) негайно закриває pending-дозволи і скасовує run;
`after_step` встановлює прапорець, який `AgentRuntime` перевіряє на межах кроків.
Відповідь `200`: `{"run_id": "...", "status": "cancelled", "mode": "instant"}`.

### `GET /v1/harness/grants` / `DELETE /v1/harness/grants/{grant_id}`

Гранти `always` (постійна пам'ять дозволів). Відповідь `GET`:
`{"grants": [{"id": "grant_...", "capability": "pc", "tool": "git_commit",
"args_fingerprint": "", "scope": "always", "created_at": 1, "expires_at": null}]}`.

## Stage 6: dynamic permissions

Статична `ToolPolicy` дозволяє дію — harness виконує її без запиту. Якщо policy
не дозволяє дію, harness **завжди** зупиняє run у `waiting_permission` і кличе
Aya; він ніколи не вирішує сам. Якщо `AYA_HARNESS_PERMISSIONS_ENABLED=false`,
дія просто відхиляється (консервативно).

Гранулярні capabilities незалежні: `fs.write`, `shell`, `sandbox`, `git.write`,
`git.destructive`, `credentials`, `network` (плюс `pc` для сумісності).
Грант на одну не дає іншої.

Перед тим як потурбувати власника, Aya може сама оцінити ризик дії
(`AYA_HARNESS_MODEL_JUDGE`, за замовчуванням `true`): рутинні локальні дії
(читання, тести, не-destructive git) дозволяються на місці. Destructive-дії
позначаються попередженням у промпті судді — модель вирішує сама за причини й
аргументів; `credentials` завжди ескалюються власнику.

```json
// Permission
{"id": "perm_...", "run_id": "run_...", "agent_id": "executor_0f...",
 "task_id": "t1", "tool": "git_commit", "args": {}, "capability": "pc",
 "scope": "once", "reason": "git_commit needs the 'pc' capability",
 "status": "pending", "decision": null, "error": null, "attempts": 0}

// Grant
{"id": "grant_...", "capability": "pc", "tool": "git_commit",
 "args_fingerprint": "", "scope": "always", "created_at": 1, "expires_at": null}
```

Події: `permission.requested`, `permission.allowed`, `permission.denied`,
`permission.failed`, `run.break`.

### Callback в Aya

```http
POST {AYA_HARNESS_AYA_URL}/v1/harness/callback
X-Harness-Timestamp: 1760000000
X-Harness-Nonce: <nonce>
X-Harness-Signature: hex(hmac_sha256(secret, "{ts}.{nonce}.{body}"))
```

Тіло:

```json
{
  "run_id": "run_...",
  "permission_id": "perm_...",
  "agent_id": "executor_0f...",
  "task_id": "t1",
  "tool": "git_commit",
  "args": {"message": "x"},
  "capability": "pc",
  "scope": "once",
  "reason": "git_commit needs the 'pc' capability"
}
```

Aya перевіряє HMAC (constant-time), вік _timestamp (±300с) і replay-nonce,
ліміт запитів; далі — policy (exact memory > config > ask). Якщо `ask` — діалог у
Telegram. Відповідь:

```json
{"decision": "allow", "scope": "session", "source": "user"}
```

Aya може відповісти `deny` (у т.ч. за timeout/помилки) або `break`. Якщо
callback недоступний — harness консервативно deny і продовжує агента з
відмовою.

## Stage 5: multi-agent orchestration

Усі ендпоінти нижче — read-only з точки зору API (зміни вносить лише
orchestrator під час `mode: "orchestrator"`). Жоден ендпоінт не віддає
повний transcript: контекст між агентами йде тільки через blackboard digest.

### Схеми

```json
// Agent
{"id": "executor_0f...", "run_id": "run_...", "role": "executor", "model": "mistral/codestral-latest",
 "status": "spawned | running | done | failed | cancelled", "parent_id": "orchestrator",
 "task_id": "t1", "metadata": {"label": "t1"}, "result": {}, "created_at": 1, "updated_at": 1}

// Plan + PlanTask
{"id": "plan_...", "run_id": "run_...", "version": 1, "goal": "...", "payload": {},
 "status": "active | superseded", "created_at": 1}
{"id": "t1", "run_id": "run_...", "plan_id": "plan_...", "description": "...",
 "assigned_role": "executor", "dependencies": [], "required_tools": ["file_read"],
 "expected_files": ["a.txt"], "acceptance_criteria": ["a.txt exists"],
 "risk_level": "low", "status": "pending | running | done | failed | conflicted | blocked",
 "agent_id": null, "result": null, "error": null, "isolation": "shared | worktree",
 "created_at": 1, "updated_at": 1}

// BlackboardEntry
{"id": 1, "run_id": "run_...", "seq": 1, "kind": "finding | decision | assumption | question | artifact | file_ref | task_result | risk",
 "source_agent": "researcher_0f...", "title": "r1", "body": "...", "refs": [],
 "confidence": "high | medium | low", "parent_id": null, "created_at": 1}

// AuditReport / CriticReview
{"id": 1, "run_id": "run_...", "agent_id": "auditor_0f...", "created_at": 1,
 "payload": {"plan_adherence": 0.9, "score": 80, "model_score": 90, "bad": [],
            "missing_requirements": [], "unexpected_changes": [], "test_results": [],
            "evidence": [], "recommendations": [], "objective": {},
            "plan_version": 1, "cycle": 0}}
{"id": 1, "run_id": "run_...", "agent_id": "critic_0f...", "cycle": 0, "decision": "approve",
 "payload": {"decision": "approve", "reasons": [], "issues": [], "raw_decision": "approve",
             "plan_version": 1, "cycle": 0}, "created_at": 1}

// AgentMessage (дзеркальні out/in рядки)
{"id": 1, "run_id": "run_...", "agent_id": "orchestrator", "seq": 1, "direction": "out",
 "kind": "task_assignment | result_delivery | clarification | status",
 "to_agent": "executor_0f...", "payload": {}, "created_at": 1}

// ResourceLock
{"run_id": "run_...", "task_id": "t1", "resource": "a.txt", "created_at": 1}
```

### Єдина ланка

```json
GET /v1/harness/runs/{run_id}/orchestration
{
  "run_id": "run_...", "status": "running", "phase": "executing", "phase_known": true,
  "cycle": 0, "plan_version": 1,
  "tasks": [{"task_id": "t1", "status": "done", "role": "executor", "agent_id": "executor_0f..."}],
  "agents": 6, "events": 42
}
```

`phase` — один з `planning | researching | executing | auditing | reviewing |
aggregating | completed | failed`. `cycle` — кількість rework-циклів
(`critic → rework`). `plan_version` — поточна версія плану.

### Агенти та їєрархія

```
GET /v1/harness/runs/{run_id}/agents      → {"agents": [Agent]}
GET /v1/harness/runs/{run_id}/agents/{id} → {"agent": Agent}
```

`parent_id` дозволяє будувати дерево (зараз усі агенти — діти `orchestrator`).

### План і задачі

```
GET /v1/harness/runs/{run_id}/plans   → {"plans": [PlanRecord]}          # усі версії
GET /v1/harness/runs/{run_id}/plan    → {"plan": PlanRecord, "tasks": [PlanTask]}
GET /v1/harness/runs/{run_id}/tasks   → {"tasks": [PlanTask]}            # по всіх версіях
```

`plan.status` = `active` для поточної версії, `superseded` для попередніх.
Зміна плану — завжди окрема подія `plan.updated` (no silent mutation).

### Blackboard

```
GET /v1/harness/runs/{run_id}/blackboard?kind=finding → {"entries": [BlackboardEntry]}
GET /v1/harness/runs/{run_id}/conflicts               → {"conflicts": [Conflict]}
```

`Conflict`: `{"type": "resource_conflict | task_result_conflict | decision_conflict",
"resource"?: "...", "entry_ids": [1,2], "detail": "..."}`.

### Аудит і критика

```
GET /v1/harness/runs/{run_id}/audit  → {"audit_reports": [AuditReport]}
GET /v1/harness/runs/{run_id}/critic → {"critic_reviews": [CriticReview]}
```

`score` = 50% модельна оцінка + 50% objective (done/total 0.6 + file coverage 0.4).
Objective-поля ніколи не перезаписуються моделлю.

### Повідомлення агентів

```
GET /v1/harness/runs/{run_id}/agent_messages → {"agent_messages": [AgentMessage]}
```

### Блокування ресурсів і worktrees

```
GET /v1/harness/runs/{run_id}/locks     → {"locks": [ResourceLock]}
GET /v1/harness/runs/{run_id}/worktrees → {"worktrees": [{"task_id","branch","path"}]}
```

### Події (готові для SSE / React)

`GET /runs/{id}/events` віддає хронологічно. Каталог подій Stage 5:

| Подія | Ключі payload |
|---|---|
| `run.started` | `goal`, `resume` |
| `agent.spawned` | `agent_id`, `role`, `task_id`, `model` |
| `agent.done` | `agent_id`, `role`, `steps`, `usage_total` |
| `agent.failed` | `agent_id`, `error` |
| `agent.cancelled` | `agent_id`, `reason` |
| `plan.created` | `version`, `tasks`, `research`, `agent_id` |
| `plan.reused` | `version` |
| `plan.updated` | `version`, `cycle`, `reason` |
| `orchestration.phase` | `phase`, `cycle` |
| `research.done` | `id`, `agent_id` |
| `research.failed` | `id`, `error` |
| `task.started` | `task_id`, `role` |
| `task.requeued` | `task_id`, `reason` |
| `task.done` | `task_id`, `agent_id`, `commit?` |
| `task.failed` | `task_id`, `error` |
| `task.conflict` | `task_id`, `conflict_files` |
| `execution.summary` | `total`, `done`, `failed_or_blocked` |
| `audit.done` | `agent_id`, `score`, `bad`, `plan_version`, `cycle` |
| `audit.reused` | `id`, `plan_version`, `cycle` |
| `critic.done` | `agent_id`, `decision`, `cycle` |
| `critic.reused` | `id`, `decision` |
| `run.done` | `decision`, `open_failures`, `cycles`, `tasks_total` |
| `run.broken` | `error` |
| `run.cancelled` | `reason` |

Формат події для SSE (`GET /api/events?run_id=…&after=<id>`):

```
data: {"id":1,"run_id":"run_...","seq":1,"kind":"...","payload":{},"created_at":1}
```

Keepalive-коментар (`: keepalive`) надсилається кожні 15 с.

## Stage 8: Web UI + SSE

UI — React + TypeScript + Vite (`harness/web`), збирається в `harness/web/dist`
і подається Axum через `tower-http::ServeDir` з `index.html` fallback (history API).
Якщо каталог не знайдено, harness працює API-only і пише попередження в лог.

Статичні маршрути: `/`, `/assets/*`, будь-який невідомий шлях → `index.html`.
Невідомий `/api/*` або `/v1/*` відповідає `404 {"error":"not found"}`, а не SPA.

Міні-API `/api/*` — ті самі handlers, що й `/v1/harness/*`, тому REST і UI не
розходяться:

| Маршрут | Опис |
|---|---|
| `GET /api/runs`, `POST /api/runs`, `DELETE /api/runs/{run_id}` | список / створення / видалення run |
| `GET /api/runs/{run_id}` | стан run |
| `POST /api/runs/{run_id}/start` | старт (`mode`, `max_steps`, `timeout_s`) |
| `POST /api/runs/{run_id}/cancel` | скасування |
| `GET /api/runs/{run_id}/events` | усі події |
| `GET /api/runs/{run_id}/messages`, `POST /api/runs/{run_id}/messages` | історія / follow-up у чат (`202` або `409`) |
| `GET /api/runs/{run_id}/tool_calls` | tool calls |
| `GET /api/runs/{run_id}/usage` | токени |
| `GET /api/runs/{run_id}/plan`, `tasks`, `agents`, `blackboard`, `audit`, `critic`, `worktrees`, `orchestration` | план, субагенти та оркестрація |
| `GET /api/runs/{run_id}/permissions` | дозволи run |
| `POST /api/runs/{run_id}/decision` | `permission_id`, `decision`, `scope` |
| `POST /api/runs/{run_id}/break` | `instant` / `after_step` |
| `GET /api/permissions?status=pending` | черга очікування (`all` — уся історія) |
| `GET /api/grants`, `DELETE /api/grants/{grant_id}` | always-гранти |
| `GET /api/models`, `/api/tools`, `/api/skills`, `/api/mcp`, `/api/repo` | моделі роутера, інструменти, skills/plugins, MCP сервери, repo |
| `GET /api/files`, `GET /api/tree`, `GET /api/file` | індекс, дерево та читання файлів `/repo` |
| `POST /api/terminal/exec` | стрімінговий NDJSON-термінал (`/repo` або `/sandbox`) |
| `GET /api/git/status`, `/api/git/diff`, `/api/git/branch`, `POST /api/git/accept`, `POST /api/git/reject` | Git статус/diff і прийняття/відхилення змін |
| `GET /api/events?run_id=…&after=…` | **SSE** потік подій (вкл. `tool.output` live stdout/stderr) |

## Stage 7: Skills / Plugins + MCP + Credentials

- **Skills & plugins** (`harness/src/skills.rs`): сканує `.claude/skills`, `.agent/skills`, `skills/`, `plugins/`, `<data>/skills`, `<data>/ext/skills` і `AYA_SKILLS_DIRS`; підтримує `SKILL.md` (YAML frontmatter `name`, `description`, `allowed-tools`), Claude `.claude-plugin/plugin.json` і ChatGPT `.well-known/ai-plugin.json`. Індекс інжектиться у system prompt, а інструмент `skill` підвантажує інструкції. API: `GET /v1/harness/skills` (`/api/skills`).
- **MCP client** (`harness/src/mcp.rs`): шукає `<data>/mcp.json`, `<repo>/.mcp.json`, `.claude/settings.json`, `.cursor/mcp.json` та `AYA_MCP_CONFIG`; підтримує `stdio` і `http`/`sse` (streamable HTTP JSON-RPC 2.0). Кожен tool реєструється як `mcp__<server>__<tool>` із capability `network`. API: `GET /v1/harness/mcp` (`/api/mcp`).
- **Credentials bridge** (`harness/src/tools/credentials.rs` + `aya/credentials.py` + `POST {AYA_HARNESS_AYA_URL}/v1/harness/credentials`): секрети залишаються тільки в Aya. Harness має лише інструмент `credentials` (`action: "list"` для маскованих посилань, `action: "proxy"` для серверного проксування HTTP-запитів із HMAC-підписом і capability `credentials`; Aya вирізає значення секрету з відповіді до повернення).

SSE не змінює місця запису: streams tail-ить таблицю `events` кожні 500 мс і
надсилає рядки з `id > after`. Падіння з'єднання → UI переходить на polling
(`setInterval`), тож жодне події не губиться назавжди.

Токен UI: якщо `auth=enabled`, береться з `localStorage` і шлеться як Bearer;
неправильний токен показує екран входу. При `auth=disabled` UI відкривається одразу.

Локальна розробка: `cd harness/web && npm install && npm run dev` — Vite проксирує
`/api/*` та `/health` на `http://127.0.0.1:8091`. Збірка для продакшену:
`npm run build` (TypeScript + Vite), результат — `harness/web/dist`, який
примазує Dockerfile.harness у контейнер.

## Стадії

| Компонент | Стан |
|---|---|
| Axum API + health | готово |
| SQLite storage + migrations | готово |
| Runs/events API | готово |
| Repo mount status | готово |
| Model router client | готово (без live smoke) |
| Run result field + migration v2 | готово |
| Messages / tool_calls / usage / checkpoints (migration v3) | готово |
| `executor_ready` у health | готово (реальна перевірка) |
| Executor loop (model + tools + budgets + retry) | готово |
| Tool registry (fs / shell / git / web) | готово |
| Git Engine (read + policy-gated write) | готово |
| Run start / cancel API | готово |
| Recovery після рестарту | готово |
| Graceful shutdown | готово |
| Multi-agent orchestrator (Planner/Brainstormer/Researcher/Executor/Auditor/Critic) | готово |
| Plan schema + валідація + версії + rework | готово |
| Dependency-aware паралельний scheduler + locks + worktrees | готово |
| Blackboard (digest, provenance, conflicts) | готово |
| Audit (model + objective) / Critic / rework cycles | готово |
| Role-based model routing + per-role budgets/timeouts | готово |
| Agent messages / orchestration read API | готово |
| Plan / audit read API | готово |
| Permissions: `ToolPolicy` + callback + decision/break API | готово |
| Permission Gate (HMAC, replay, rate limit, redact) | готово |
| Permission storage (migration v5) + grants | готово |
| Aya callback + policy + Telegram dialogue | готово |
| Web UI (React + TS + Vite), статика в Axum | готово |
| `/api/*` міні-API + SSE `/api/events` | готово |
| Skills / plugins / MCP / credentials bridge | готово |
| Workspace IDE (Explorer, Terminal, Diff accept/reject, Tool streaming, Concurrent runs) | готово |
| Stage 10: повна автономність без OpenCode/ToolPack | готово |
