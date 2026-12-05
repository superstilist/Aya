use std::fs;
use std::path::Path;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::error::HarnessError;

const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    task TEXT NOT NULL,
    plan TEXT,
    model TEXT,
    agents TEXT NOT NULL DEFAULT '{}',
    budgets TEXT NOT NULL DEFAULT '{}',
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run_seq ON events(run_id, seq);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_run_seq ON messages(run_id, seq);

CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    tool TEXT NOT NULL,
    args TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT,
    error TEXT,
    duration_ms INTEGER,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_calls_run_seq ON tool_calls(run_id, seq);

CREATE TABLE IF NOT EXISTS permissions (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    args TEXT NOT NULL,
    scope TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    decision TEXT,
    created_at INTEGER NOT NULL,
    decided_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_permissions_run ON permissions(run_id);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_run ON audit(run_id);

"#;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Run {
    pub id: String,
    pub status: String,
    pub task: String,
    pub plan: Option<String>,
    pub model: Option<String>,
    pub agents: Value,
    pub budgets: Value,
    pub metadata: Value,
    pub result: Value,
    pub created_at: i64,
    pub updated_at: i64,
}

impl Run {
    pub fn new(task: impl Into<String>) -> Self {
        let now = now_millis();
        Self {
            id: format!("run_{}", Uuid::new_v4().simple()),
            status: "created".into(),
            task: task.into(),
            plan: None,
            model: None,
            agents: Value::Object(Default::default()),
            budgets: Value::Object(Default::default()),
            metadata: Value::Object(Default::default()),
            result: Value::Null,
            created_at: now,
            updated_at: now,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Event {
    pub id: i64,
    pub run_id: String,
    pub seq: i64,
    pub kind: String,
    pub payload: Value,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct Message {
    pub id: i64,
    pub run_id: String,
    pub seq: i64,
    pub role: String,
    pub content: String,
    pub agent_id: String,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct ToolCallRecord {
    pub id: i64,
    pub run_id: String,
    pub seq: i64,
    pub tool: String,
    pub args: Value,
    pub status: String,
    pub result: Option<String>,
    pub error: Option<String>,
    pub duration_ms: Option<i64>,
    pub agent_id: String,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct UsageRecord {
    pub id: i64,
    pub run_id: String,
    pub seq: i64,
    pub model: String,
    pub prompt_tokens: i64,
    pub completion_tokens: i64,
    pub agent_id: String,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct Checkpoint {
    pub id: i64,
    pub run_id: String,
    pub seq: i64,
    pub state: Value,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct AgentRecord {
    pub id: String,
    pub run_id: String,
    pub role: String,
    pub model: String,
    pub status: String,
    pub parent_id: Option<String>,
    pub task_id: Option<String>,
    pub metadata: Value,
    pub result: Value,
    pub created_at: i64,
    pub updated_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct PlanRecord {
    pub id: String,
    pub run_id: String,
    pub version: i64,
    pub goal: String,
    pub payload: Value,
    pub status: String,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct PlanTask {
    pub id: String,
    pub run_id: String,
    pub plan_id: String,
    pub description: String,
    pub assigned_role: String,
    pub dependencies: Value,
    pub required_tools: Value,
    pub expected_files: Value,
    pub acceptance_criteria: Value,
    pub risk_level: String,
    pub status: String,
    pub agent_id: Option<String>,
    pub result: Option<String>,
    pub error: Option<String>,
    pub isolation: String,
    pub created_at: i64,
    pub updated_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct BlackboardEntry {
    pub id: i64,
    pub run_id: String,
    pub seq: i64,
    pub kind: String,
    pub source_agent: String,
    pub title: String,
    pub body: String,
    pub refs: Value,
    pub confidence: String,
    pub parent_id: Option<i64>,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct AuditReport {
    pub id: i64,
    pub run_id: String,
    pub agent_id: Option<String>,
    pub payload: Value,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct CriticReview {
    pub id: i64,
    pub run_id: String,
    pub agent_id: Option<String>,
    pub cycle: i64,
    pub payload: Value,
    pub decision: String,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct AgentMessage {
    pub id: i64,
    pub run_id: String,
    pub agent_id: String,
    pub seq: i64,
    pub direction: String,
    pub kind: String,
    pub to_agent: Option<String>,
    pub payload: Value,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct ResourceLock {
    pub run_id: String,
    pub task_id: String,
    pub resource: String,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize)]
pub struct PermissionRecord {
    pub id: String,
    pub run_id: String,
    pub agent_id: String,
    pub task_id: Option<String>,
    pub tool: String,
    pub args: Value,
    pub capability: String,
    pub scope: String,
    pub reason: String,
    pub status: String,
    pub decision: Option<String>,
    pub error: Option<String>,
    pub attempts: i64,
    pub created_at: i64,
    pub decided_at: Option<i64>,
}

#[derive(Debug, Clone, Serialize)]
pub struct PermissionGrant {
    pub id: String,
    pub capability: String,
    pub tool: String,
    pub args_fingerprint: String,
    pub scope: String,
    pub created_at: i64,
    pub expires_at: Option<i64>,
}

pub trait Storage: Send + Sync {
    fn create_run(&self, run: &Run) -> Result<(), HarnessError>;
    fn get_run(&self, run_id: &str) -> Result<Option<Run>, HarnessError>;
    fn list_runs(&self, limit: usize) -> Result<Vec<Run>, HarnessError>;
    fn delete_run(&self, run_id: &str) -> Result<bool, HarnessError>;
    fn set_run_status(&self, run_id: &str, status: &str) -> Result<(), HarnessError>;
    fn set_run_result(&self, run_id: &str, result: &Value) -> Result<(), HarnessError>;
    fn set_run_metadata(&self, run_id: &str, metadata: &Value) -> Result<(), HarnessError>;
    fn append_event(&self, run_id: &str, kind: &str, payload: &Value) -> Result<i64, HarnessError>;
    fn list_events(&self, run_id: &str) -> Result<Vec<Event>, HarnessError>;
    /// Stage 8: events with `id > after`, ordered by seq. Backs the web UI's
    /// SSE stream.
    fn list_events_after(&self, run_id: &str, after: i64) -> Result<Vec<Event>, HarnessError>;
    fn append_message(&self, run_id: &str, role: &str, content: &str) -> Result<i64, HarnessError>;
    fn list_messages(&self, run_id: &str) -> Result<Vec<Message>, HarnessError>;
    fn record_tool_call(
        &self,
        run_id: &str,
        tool: &str,
        args: &Value,
        status: &str,
        result: Option<&str>,
        error: Option<&str>,
        duration_ms: Option<i64>,
    ) -> Result<i64, HarnessError>;
    fn list_tool_calls(&self, run_id: &str) -> Result<Vec<ToolCallRecord>, HarnessError>;
    fn record_usage(
        &self,
        run_id: &str,
        model: &str,
        prompt_tokens: i64,
        completion_tokens: i64,
    ) -> Result<i64, HarnessError>;
    fn list_usage(&self, run_id: &str) -> Result<Vec<UsageRecord>, HarnessError>;
    fn append_checkpoint(&self, run_id: &str, state: &Value) -> Result<i64, HarnessError>;
    fn list_checkpoints(&self, run_id: &str) -> Result<Vec<Checkpoint>, HarnessError>;

    // --- multi-agent orchestration -------------------------------------
    fn create_agent(&self, agent: &AgentRecord) -> Result<(), HarnessError>;
    fn get_agent(&self, agent_id: &str) -> Result<Option<AgentRecord>, HarnessError>;
    fn list_agents(&self, run_id: &str) -> Result<Vec<AgentRecord>, HarnessError>;
    fn set_agent_status(&self, agent_id: &str, status: &str) -> Result<(), HarnessError>;
    fn set_agent_result(&self, agent_id: &str, result: &Value) -> Result<(), HarnessError>;

    fn create_plan(&self, plan: &PlanRecord) -> Result<(), HarnessError>;
    fn list_plans(&self, run_id: &str) -> Result<Vec<PlanRecord>, HarnessError>;
    fn latest_plan(&self, run_id: &str) -> Result<Option<PlanRecord>, HarnessError>;
    fn set_plan_status(&self, plan_id: &str, status: &str) -> Result<(), HarnessError>;
    fn create_plan_task(&self, task: &PlanTask) -> Result<(), HarnessError>;
    fn list_plan_tasks(&self, run_id: &str) -> Result<Vec<PlanTask>, HarnessError>;
    fn set_plan_task_status(
        &self,
        plan_id: &str,
        task_id: &str,
        status: &str,
        agent_id: Option<&str>,
    ) -> Result<(), HarnessError>;
    fn set_plan_task_result(
        &self,
        plan_id: &str,
        task_id: &str,
        result: Option<&str>,
        error: Option<&str>,
    ) -> Result<(), HarnessError>;

    fn append_blackboard(&self, entry: &BlackboardEntry) -> Result<i64, HarnessError>;
    fn list_blackboard(
        &self,
        run_id: &str,
        kind: Option<&str>,
    ) -> Result<Vec<BlackboardEntry>, HarnessError>;

    fn append_audit(&self, report: &AuditReport) -> Result<i64, HarnessError>;
    fn list_audit(&self, run_id: &str) -> Result<Vec<AuditReport>, HarnessError>;
    fn append_critic(&self, review: &CriticReview) -> Result<i64, HarnessError>;
    fn list_critic(&self, run_id: &str) -> Result<Vec<CriticReview>, HarnessError>;

    fn append_agent_message(&self, message: &AgentMessage) -> Result<i64, HarnessError>;
    fn list_agent_messages(&self, run_id: &str) -> Result<Vec<AgentMessage>, HarnessError>;

    fn append_agent_turn(
        &self,
        run_id: &str,
        agent_id: &str,
        role: &str,
        content: &str,
    ) -> Result<i64, HarnessError>;
    fn record_agent_tool_call(
        &self,
        run_id: &str,
        agent_id: &str,
        tool: &str,
        args: &Value,
        status: &str,
        result: Option<&str>,
        error: Option<&str>,
        duration_ms: Option<i64>,
    ) -> Result<i64, HarnessError>;
    fn record_agent_usage(
        &self,
        run_id: &str,
        agent_id: &str,
        model: &str,
        prompt_tokens: i64,
        completion_tokens: i64,
    ) -> Result<i64, HarnessError>;

    fn acquire_lock(
        &self,
        run_id: &str,
        task_id: &str,
        resource: &str,
    ) -> Result<(), HarnessError>;
    fn release_locks(&self, run_id: &str, task_id: &str) -> Result<(), HarnessError>;
    fn list_locks(&self, run_id: &str) -> Result<Vec<ResourceLock>, HarnessError>;
    fn release_run_locks(&self, run_id: &str) -> Result<(), HarnessError>;

    // --- stage 6: permission gate --------------------------------------
    fn create_permission(&self, permission: &PermissionRecord) -> Result<(), HarnessError>;
    fn get_permission(&self, id: &str) -> Result<Option<PermissionRecord>, HarnessError>;
    fn list_permissions(&self, run_id: &str) -> Result<Vec<PermissionRecord>, HarnessError>;
    fn list_permissions_with_status(
        &self,
        status: &str,
    ) -> Result<Vec<PermissionRecord>, HarnessError>;
    fn decide_permission(
        &self,
        id: &str,
        status: &str,
        decision: Option<&str>,
        error: Option<&str>,
        attempts: i64,
    ) -> Result<(), HarnessError>;
    fn add_permission_grant(&self, grant: &PermissionGrant) -> Result<(), HarnessError>;
    fn list_permission_grants(&self) -> Result<Vec<PermissionGrant>, HarnessError>;
    fn revoke_permission_grant(&self, id: &str) -> Result<(), HarnessError>;
}

#[derive(Debug)]
pub struct SqliteStorage {
    conn: Mutex<Connection>,
}

impl SqliteStorage {
    pub fn open(path: &Path) -> Result<Self, HarnessError> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).map_err(|error| {
                HarnessError::Internal(format!("create data dir {}: {error}", parent.display()))
            })?;
        }
        let conn = Connection::open(path).map_err(|error| {
            HarnessError::Internal(format!("open sqlite {}: {error}", path.display()))
        })?;
        conn.execute_batch("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;")
            .map_err(|error| HarnessError::Internal(format!("sqlite pragma: {error}")))?;
        let version: i64 = conn
            .query_row("PRAGMA user_version", [], |row| row.get(0))
            .map_err(|error| HarnessError::Internal(format!("sqlite version: {error}")))?;
        if version < 1 {
            conn.execute_batch(SCHEMA)
                .map_err(|error| HarnessError::Internal(format!("sqlite migration v1: {error}")))?;
            conn.execute_batch("PRAGMA user_version=1;")
                .map_err(|error| HarnessError::Internal(format!("sqlite set version: {error}")))?;
        }
        if version < 2 {
            conn.execute_batch("ALTER TABLE runs ADD COLUMN result TEXT;")
                .map_err(|error| HarnessError::Internal(format!("sqlite migration v2: {error}")))?;
            conn.execute_batch("PRAGMA user_version=2;")
                .map_err(|error| HarnessError::Internal(format!("sqlite set version: {error}")))?;
        }
        if version < 3 {
            conn.execute_batch(
                "CREATE TABLE IF NOT EXISTS usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_usage_run ON usage(run_id);
                CREATE TABLE IF NOT EXISTS checkpoints (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_checkpoints_run ON checkpoints(run_id);",
            )
            .map_err(|error| HarnessError::Internal(format!("sqlite migration v3: {error}")))?;
            conn.execute_batch("PRAGMA user_version=3;")
                .map_err(|error| HarnessError::Internal(format!("sqlite set version: {error}")))?;
        }
        if version < 4 {
            conn.execute_batch(
                // `plans` was declared by the pre-Stage-5 schema but never used;
                // v4 replaces it with the versioned plan shape.
                "DROP TABLE IF EXISTS plans;
                ALTER TABLE messages ADD COLUMN agent_id TEXT NOT NULL DEFAULT '';
                ALTER TABLE tool_calls ADD COLUMN agent_id TEXT NOT NULL DEFAULT '';
                ALTER TABLE usage ADD COLUMN agent_id TEXT NOT NULL DEFAULT '';
                CREATE TABLE IF NOT EXISTS agents (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    model TEXT NOT NULL,
                    status TEXT NOT NULL,
                    parent_id TEXT,
                    task_id TEXT,
                    metadata TEXT NOT NULL DEFAULT '{}',
                    result TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_agents_run ON agents(run_id);
                CREATE TABLE IF NOT EXISTS plans (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    goal TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_plans_run ON plans(run_id);
                CREATE TABLE IF NOT EXISTS plan_tasks (
                    id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    plan_id TEXT NOT NULL,
                    description TEXT NOT NULL,
                    assigned_role TEXT NOT NULL,
                    dependencies TEXT NOT NULL DEFAULT '[]',
                    required_tools TEXT NOT NULL DEFAULT '[]',
                    expected_files TEXT NOT NULL DEFAULT '[]',
                    acceptance_criteria TEXT NOT NULL DEFAULT '[]',
                    risk_level TEXT NOT NULL DEFAULT 'low',
                    status TEXT NOT NULL DEFAULT 'pending',
                    agent_id TEXT,
                    result TEXT,
                    error TEXT,
                    isolation TEXT NOT NULL DEFAULT 'shared',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (plan_id, id)
                );
                CREATE INDEX IF NOT EXISTS idx_plan_tasks_run ON plan_tasks(run_id);
                CREATE TABLE IF NOT EXISTS blackboard_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    source_agent TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    refs TEXT NOT NULL DEFAULT '[]',
                    confidence TEXT NOT NULL DEFAULT 'medium',
                    parent_id INTEGER,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_blackboard_run ON blackboard_entries(run_id, seq);
                CREATE TABLE IF NOT EXISTS audit_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    agent_id TEXT,
                    payload TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_reports_run ON audit_reports(run_id);
                CREATE TABLE IF NOT EXISTS critic_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    agent_id TEXT,
                    cycle INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_critic_reviews_run ON critic_reviews(run_id);
                CREATE TABLE IF NOT EXISTS agent_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    direction TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    to_agent TEXT,
                    payload TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_agent_messages_run
                    ON agent_messages(run_id, agent_id);
                CREATE TABLE IF NOT EXISTS resource_locks (
                    run_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY (run_id, resource)
                );",
            )
            .map_err(|error| HarnessError::Internal(format!("sqlite migration v4: {error}")))?;
            conn.execute_batch("PRAGMA user_version=4;")
                .map_err(|error| HarnessError::Internal(format!("sqlite set version: {error}")))?;
        }
        if version < 5 {
            // Stage 6: permission requests gain attribution and capability,
            // plus a durable store for "always" grants.
            conn.execute_batch(
                "ALTER TABLE permissions ADD COLUMN agent_id TEXT NOT NULL DEFAULT '';
                 ALTER TABLE permissions ADD COLUMN task_id TEXT;
                 ALTER TABLE permissions ADD COLUMN capability TEXT NOT NULL DEFAULT 'pc';
                 ALTER TABLE permissions ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
                 ALTER TABLE permissions ADD COLUMN error TEXT;
                 CREATE TABLE IF NOT EXISTS permission_grants (
                     id TEXT PRIMARY KEY,
                     capability TEXT NOT NULL,
                     tool TEXT NOT NULL,
                     args_fingerprint TEXT NOT NULL DEFAULT '',
                     scope TEXT NOT NULL,
                     created_at INTEGER NOT NULL,
                     expires_at INTEGER
                 );
                 CREATE INDEX IF NOT EXISTS idx_permission_grants_cap
                     ON permission_grants(capability, tool);",
            )
            .map_err(|error| HarnessError::Internal(format!("sqlite migration v5: {error}")))?;
            conn.execute_batch("PRAGMA user_version=5;")
                .map_err(|error| HarnessError::Internal(format!("sqlite set version: {error}")))?;
        } else if version > 5 {
            return Err(HarnessError::Internal(format!(
                "unsupported sqlite schema version {version}"
            )));
        }
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }
}

impl Storage for SqliteStorage {
    fn create_run(&self, run: &Run) -> Result<(), HarnessError> {
        {
            let conn = lock(&self.conn)?;
            let agents = serde_json::to_string(&run.agents).map_err(json_error)?;
            let budgets = serde_json::to_string(&run.budgets).map_err(json_error)?;
            let metadata = serde_json::to_string(&run.metadata).map_err(json_error)?;
            let result = serde_json::to_string(&run.result).map_err(json_error)?;
            conn.execute(
                "INSERT INTO runs (id, status, task, plan, model, agents, budgets, metadata, result, created_at, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)",
                params![
                    run.id,
                    run.status,
                    run.task,
                    run.plan,
                    run.model,
                    agents,
                    budgets,
                    metadata,
                    result,
                    run.created_at,
                    run.updated_at
                ],
            )
            .map_err(|error| HarnessError::Internal(format!("insert run: {error}")))?;
        }
        self.append_event(
            &run.id,
            "run.created",
            &serde_json::json!({"task": run.task, "status": run.status}),
        )?;
        Ok(())
    }

    fn get_run(&self, run_id: &str) -> Result<Option<Run>, HarnessError> {
        let conn = lock(&self.conn)?;
        let run = conn
            .query_row(
                "SELECT id, status, task, plan, model, agents, budgets, metadata, result, created_at, updated_at
                 FROM runs WHERE id = ?1",
                params![run_id],
                row_to_run,
            )
            .optional()
            .map_err(|error| HarnessError::Internal(format!("get run: {error}")))?;
        Ok(run)
    }

    fn list_runs(&self, limit: usize) -> Result<Vec<Run>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT id, status, task, plan, model, agents, budgets, metadata, result, created_at, updated_at
                      FROM runs ORDER BY created_at DESC LIMIT ?1")
            .map_err(|error| HarnessError::Internal(format!("prepare list runs: {error}")))?;
        let rows = statement
            .query_map(params![limit as i64], row_to_run)
            .map_err(|error| HarnessError::Internal(format!("list runs: {error}")))?;
        let mut runs = Vec::new();
        for row in rows {
            runs.push(row.map_err(|error| HarnessError::Internal(format!("run row: {error}")))?);
        }
        Ok(runs)
    }

    fn delete_run(&self, run_id: &str) -> Result<bool, HarnessError> {
        let mut conn = lock(&self.conn)?;
        let tx = conn
            .transaction()
            .map_err(|error| HarnessError::Internal(format!("begin delete run: {error}")))?;
        for table in [
            "events",
            "messages",
            "tool_calls",
            "permissions",
            "audit",
            "usage",
            "checkpoints",
            "agents",
            "plans",
            "plan_tasks",
            "blackboard_entries",
            "audit_reports",
            "critic_reviews",
            "agent_messages",
            "resource_locks",
        ] {
            let sql = format!("DELETE FROM {table} WHERE run_id = ?1");
            tx.execute(&sql, params![run_id])
                .map_err(|error| HarnessError::Internal(format!("delete {table}: {error}")))?;
        }
        let deleted = tx
            .execute("DELETE FROM runs WHERE id = ?1", params![run_id])
            .map_err(|error| HarnessError::Internal(format!("delete run: {error}")))?;
        tx.commit()
            .map_err(|error| HarnessError::Internal(format!("commit delete run: {error}")))?;
        Ok(deleted > 0)
    }

    fn set_run_status(&self, run_id: &str, status: &str) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "UPDATE runs SET status = ?1, updated_at = ?2 WHERE id = ?3",
            params![status, now_millis(), run_id],
        )
        .map_err(|error| HarnessError::Internal(format!("update run status: {error}")))?;
        Ok(())
    }

    fn set_run_result(&self, run_id: &str, result: &Value) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        let result = serde_json::to_string(result).map_err(json_error)?;
        conn.execute(
            "UPDATE runs SET result = ?1, updated_at = ?2 WHERE id = ?3",
            params![result, now_millis(), run_id],
        )
        .map_err(|error| HarnessError::Internal(format!("update run result: {error}")))?;
        Ok(())
    }

    fn set_run_metadata(&self, run_id: &str, metadata: &Value) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        let current: Option<String> = conn
            .query_row(
                "SELECT metadata FROM runs WHERE id = ?1",
                params![run_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|error| HarnessError::Internal(format!("read run metadata: {error}")))?;
        let mut merged = current
            .and_then(|raw| serde_json::from_str::<Value>(&raw).ok())
            .and_then(|value| value.as_object().cloned())
            .unwrap_or_default();
        if let Some(patch) = metadata.as_object() {
            for (key, value) in patch {
                merged.insert(key.clone(), value.clone());
            }
        }
        let serialized = serde_json::to_string(&Value::Object(merged)).map_err(json_error)?;
        conn.execute(
            "UPDATE runs SET metadata = ?1, updated_at = ?2 WHERE id = ?3",
            params![serialized, now_millis(), run_id],
        )
        .map_err(|error| HarnessError::Internal(format!("update run metadata: {error}")))?;
        Ok(())
    }

    fn append_event(&self, run_id: &str, kind: &str, payload: &Value) -> Result<i64, HarnessError> {
        let mut conn = lock(&self.conn)?;
        let tx = conn
            .transaction()
            .map_err(|error| HarnessError::Internal(format!("begin event: {error}")))?;
        let next_seq: i64 = tx
            .query_row(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE run_id = ?1",
                params![run_id],
                |row| row.get(0),
            )
            .map_err(|error| HarnessError::Internal(format!("event seq: {error}")))?;
        tx.execute(
            "INSERT INTO events (run_id, seq, kind, payload, created_at) VALUES (?1, ?2, ?3, ?4, ?5)",
            params![run_id, next_seq, kind, serde_json::to_string(payload).map_err(json_error)?, now_millis()],
        )
        .map_err(|error| HarnessError::Internal(format!("insert event: {error}")))?;
        let id = tx.last_insert_rowid();
        tx.commit()
            .map_err(|error| HarnessError::Internal(format!("commit event: {error}")))?;
        Ok(id)
    }

    fn list_events(&self, run_id: &str) -> Result<Vec<Event>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT id, run_id, seq, kind, payload, created_at FROM events WHERE run_id = ?1 ORDER BY seq ASC")
            .map_err(|error| HarnessError::Internal(format!("prepare events: {error}")))?;
        let rows = statement
            .query_map(params![run_id], |row| {
                let payload: String = row.get(4)?;
                Ok(Event {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    seq: row.get(2)?,
                    kind: row.get(3)?,
                    payload: serde_json::from_str(&payload).unwrap_or(Value::Null),
                    created_at: row.get(5)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list events: {error}")))?;
        let mut events = Vec::new();
        for row in rows {
            events
                .push(row.map_err(|error| HarnessError::Internal(format!("event row: {error}")))?);
        }
        Ok(events)
    }

    fn list_events_after(&self, run_id: &str, after: i64) -> Result<Vec<Event>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare(
                "SELECT id, run_id, seq, kind, payload, created_at FROM events \
                 WHERE run_id = ?1 AND id > ?2 ORDER BY seq ASC",
            )
            .map_err(|error| HarnessError::Internal(format!("prepare events after: {error}")))?;
        let rows = statement
            .query_map(params![run_id, after], |row| {
                let payload: String = row.get(4)?;
                Ok(Event {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    seq: row.get(2)?,
                    kind: row.get(3)?,
                    payload: serde_json::from_str(&payload).unwrap_or(Value::Null),
                    created_at: row.get(5)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list events after: {error}")))?;
        let mut events = Vec::new();
        for row in rows {
            events.push(
                row.map_err(|error| HarnessError::Internal(format!("event row: {error}")))?,
            );
        }
        Ok(events)
    }

    fn append_message(&self, run_id: &str, role: &str, content: &str) -> Result<i64, HarnessError> {
        let now = now_millis();
        self.with_conn(|conn| {
            let seq = Self::seq_for(conn, "messages", run_id)?;
            conn.execute(
                "INSERT INTO messages (run_id, seq, role, content, created_at) VALUES (?1, ?2, ?3, ?4, ?5)",
                params![run_id, seq, role, content, now],
            )
            .map_err(|error| HarnessError::Internal(format!("insert message: {error}")))?;
            Ok(conn.last_insert_rowid())
        })
    }

    fn list_messages(&self, run_id: &str) -> Result<Vec<Message>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT id, run_id, seq, role, content, agent_id, created_at
                      FROM messages WHERE run_id = ?1 ORDER BY seq ASC")
            .map_err(|error| HarnessError::Internal(format!("prepare messages: {error}")))?;
        let rows = statement
            .query_map(params![run_id], |row| {
                Ok(Message {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    seq: row.get(2)?,
                    role: row.get(3)?,
                    content: row.get(4)?,
                    agent_id: row.get(5)?,
                    created_at: row.get(6)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list messages: {error}")))?;
        let mut messages = Vec::new();
        for row in rows {
            messages.push(
                row.map_err(|error| HarnessError::Internal(format!("message row: {error}")))?,
            );
        }
        Ok(messages)
    }

    fn record_tool_call(
        &self,
        run_id: &str,
        tool: &str,
        args: &Value,
        status: &str,
        result: Option<&str>,
        error: Option<&str>,
        duration_ms: Option<i64>,
    ) -> Result<i64, HarnessError> {
        let now = now_millis();
        let args = serde_json::to_string(args).map_err(json_error)?;
        self.with_conn(|conn| {
            let seq = Self::seq_for(conn, "tool_calls", run_id)?;
            conn.execute(
                "INSERT INTO tool_calls (run_id, seq, tool, args, status, result, error, duration_ms, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
                params![run_id, seq, tool, args, status, result, error, duration_ms, now],
            )
            .map_err(|error| HarnessError::Internal(format!("insert tool call: {error}")))?;
            Ok(conn.last_insert_rowid())
        })
    }

    fn list_tool_calls(&self, run_id: &str) -> Result<Vec<ToolCallRecord>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare(
                "SELECT id, run_id, seq, tool, args, status, result, error, duration_ms, agent_id, created_at
                      FROM tool_calls WHERE run_id = ?1 ORDER BY seq ASC",
            )
            .map_err(|error| HarnessError::Internal(format!("prepare tool calls: {error}")))?;
        let rows = statement
            .query_map(params![run_id], |row| {
                let args: String = row.get(4)?;
                Ok(ToolCallRecord {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    seq: row.get(2)?,
                    tool: row.get(3)?,
                    args: serde_json::from_str(&args).unwrap_or(Value::Null),
                    status: row.get(5)?,
                    result: row.get(6)?,
                    error: row.get(7)?,
                    duration_ms: row.get(8)?,
                    agent_id: row.get(9)?,
                    created_at: row.get(10)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list tool calls: {error}")))?;
        let mut calls = Vec::new();
        for row in rows {
            calls.push(
                row.map_err(|error| HarnessError::Internal(format!("tool call row: {error}")))?,
            );
        }
        Ok(calls)
    }

    fn record_usage(
        &self,
        run_id: &str,
        model: &str,
        prompt_tokens: i64,
        completion_tokens: i64,
    ) -> Result<i64, HarnessError> {
        let now = now_millis();
        self.with_conn(|conn| {
            let seq = Self::seq_for(conn, "usage", run_id)?;
            conn.execute(
                "INSERT INTO usage (run_id, seq, model, prompt_tokens, completion_tokens, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                params![run_id, seq, model, prompt_tokens, completion_tokens, now],
            )
            .map_err(|error| HarnessError::Internal(format!("insert usage: {error}")))?;
            Ok(conn.last_insert_rowid())
        })
    }

    fn list_usage(&self, run_id: &str) -> Result<Vec<UsageRecord>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare(
                "SELECT id, run_id, seq, model, prompt_tokens, completion_tokens, agent_id, created_at
                      FROM usage WHERE run_id = ?1 ORDER BY seq ASC",
            )
            .map_err(|error| HarnessError::Internal(format!("prepare usage: {error}")))?;
        let rows = statement
            .query_map(params![run_id], |row| {
                Ok(UsageRecord {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    seq: row.get(2)?,
                    model: row.get(3)?,
                    prompt_tokens: row.get(4)?,
                    completion_tokens: row.get(5)?,
                    agent_id: row.get(6)?,
                    created_at: row.get(7)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list usage: {error}")))?;
        let mut usage = Vec::new();
        for row in rows {
            usage.push(row.map_err(|error| HarnessError::Internal(format!("usage row: {error}")))?);
        }
        Ok(usage)
    }

    fn append_checkpoint(&self, run_id: &str, state: &Value) -> Result<i64, HarnessError> {
        let now = now_millis();
        let state = serde_json::to_string(state).map_err(json_error)?;
        self.with_conn(|conn| {
            let seq = Self::seq_for(conn, "checkpoints", run_id)?;
            conn.execute(
                "INSERT INTO checkpoints (run_id, seq, state, created_at) VALUES (?1, ?2, ?3, ?4)",
                params![run_id, seq, state, now],
            )
            .map_err(|error| HarnessError::Internal(format!("insert checkpoint: {error}")))?;
            Ok(conn.last_insert_rowid())
        })
    }

    fn list_checkpoints(&self, run_id: &str) -> Result<Vec<Checkpoint>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT id, run_id, seq, state, created_at FROM checkpoints WHERE run_id = ?1 ORDER BY seq ASC")
            .map_err(|error| HarnessError::Internal(format!("prepare checkpoints: {error}")))?;
        let rows = statement
            .query_map(params![run_id], |row| {
                let state: String = row.get(3)?;
                Ok(Checkpoint {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    seq: row.get(2)?,
                    state: serde_json::from_str(&state).unwrap_or(Value::Null),
                    created_at: row.get(4)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list checkpoints: {error}")))?;
        let mut checkpoints = Vec::new();
        for row in rows {
            checkpoints.push(
                row.map_err(|error| HarnessError::Internal(format!("checkpoint row: {error}")))?,
            );
        }
        Ok(checkpoints)
    }

    fn create_agent(&self, agent: &AgentRecord) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "INSERT INTO agents
                (id, run_id, role, model, status, parent_id, task_id, metadata, result, created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)",
            params![
                agent.id,
                agent.run_id,
                agent.role,
                agent.model,
                agent.status,
                agent.parent_id,
                agent.task_id,
                serde_json::to_string(&agent.metadata).map_err(json_error)?,
                serde_json::to_string(&agent.result).map_err(json_error)?,
                agent.created_at,
                agent.updated_at
            ],
        )
        .map_err(|error| HarnessError::Internal(format!("insert agent: {error}")))?;
        Ok(())
    }

    fn get_agent(&self, agent_id: &str) -> Result<Option<AgentRecord>, HarnessError> {
        let conn = lock(&self.conn)?;
        conn.query_row(
            "SELECT id, run_id, role, model, status, parent_id, task_id, metadata, result, created_at, updated_at
             FROM agents WHERE id = ?1",
            params![agent_id],
            row_to_agent,
        )
        .optional()
        .map_err(|error| HarnessError::Internal(format!("get agent: {error}")))
    }

    fn list_agents(&self, run_id: &str) -> Result<Vec<AgentRecord>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT id, run_id, role, model, status, parent_id, task_id, metadata, result, created_at, updated_at
                      FROM agents WHERE run_id = ?1 ORDER BY created_at ASC")
            .map_err(|error| HarnessError::Internal(format!("prepare agents: {error}")))?;
        let rows = statement
            .query_map(params![run_id], row_to_agent)
            .map_err(|error| HarnessError::Internal(format!("list agents: {error}")))?;
        let mut agents = Vec::new();
        for row in rows {
            agents.push(row.map_err(|error| HarnessError::Internal(format!("agent row: {error}")))?);
        }
        Ok(agents)
    }

    fn set_agent_status(&self, agent_id: &str, status: &str) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "UPDATE agents SET status = ?1, updated_at = ?2 WHERE id = ?3",
            params![status, now_millis(), agent_id],
        )
        .map_err(|error| HarnessError::Internal(format!("update agent status: {error}")))?;
        Ok(())
    }

    fn set_agent_result(&self, agent_id: &str, result: &Value) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "UPDATE agents SET result = ?1, updated_at = ?2 WHERE id = ?3",
            params![serde_json::to_string(result).map_err(json_error)?, now_millis(), agent_id],
        )
        .map_err(|error| HarnessError::Internal(format!("update agent result: {error}")))?;
        Ok(())
    }

    fn create_plan(&self, plan: &PlanRecord) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "INSERT INTO plans (id, run_id, version, goal, payload, status, created_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![
                plan.id,
                plan.run_id,
                plan.version,
                plan.goal,
                serde_json::to_string(&plan.payload).map_err(json_error)?,
                plan.status,
                plan.created_at
            ],
        )
        .map_err(|error| HarnessError::Internal(format!("insert plan: {error}")))?;
        Ok(())
    }

    fn list_plans(&self, run_id: &str) -> Result<Vec<PlanRecord>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT id, run_id, version, goal, payload, status, created_at
                      FROM plans WHERE run_id = ?1 ORDER BY version ASC")
            .map_err(|error| HarnessError::Internal(format!("prepare plans: {error}")))?;
        let rows = statement
            .query_map(params![run_id], |row| {
                let payload: String = row.get(4)?;
                Ok(PlanRecord {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    version: row.get(2)?,
                    goal: row.get(3)?,
                    payload: serde_json::from_str(&payload).unwrap_or(Value::Null),
                    status: row.get(5)?,
                    created_at: row.get(6)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list plans: {error}")))?;
        let mut plans = Vec::new();
        for row in rows {
            plans.push(row.map_err(|error| HarnessError::Internal(format!("plan row: {error}")))?);
        }
        Ok(plans)
    }

    fn latest_plan(&self, run_id: &str) -> Result<Option<PlanRecord>, HarnessError> {
        let conn = lock(&self.conn)?;
        conn.query_row(
            "SELECT id, run_id, version, goal, payload, status, created_at
             FROM plans WHERE run_id = ?1 ORDER BY version DESC LIMIT 1",
            params![run_id],
            |row| {
                let payload: String = row.get(4)?;
                Ok(PlanRecord {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    version: row.get(2)?,
                    goal: row.get(3)?,
                    payload: serde_json::from_str(&payload).unwrap_or(Value::Null),
                    status: row.get(5)?,
                    created_at: row.get(6)?,
                })
            },
        )
        .optional()
        .map_err(|error| HarnessError::Internal(format!("latest plan: {error}")))
    }

    fn set_plan_status(&self, plan_id: &str, status: &str) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "UPDATE plans SET status = ?1 WHERE id = ?2",
            params![status, plan_id],
        )
        .map_err(|error| HarnessError::Internal(format!("update plan status: {error}")))?;
        Ok(())
    }

    fn create_plan_task(&self, task: &PlanTask) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "INSERT INTO plan_tasks
                (id, run_id, plan_id, description, assigned_role, dependencies, required_tools,
                 expected_files, acceptance_criteria, risk_level, status, agent_id, result, error,
                 isolation, created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17)",
            params![
                task.id,
                task.run_id,
                task.plan_id,
                task.description,
                task.assigned_role,
                serde_json::to_string(&task.dependencies).map_err(json_error)?,
                serde_json::to_string(&task.required_tools).map_err(json_error)?,
                serde_json::to_string(&task.expected_files).map_err(json_error)?,
                serde_json::to_string(&task.acceptance_criteria).map_err(json_error)?,
                task.risk_level,
                task.status,
                task.agent_id,
                task.result,
                task.error,
                task.isolation,
                task.created_at,
                task.updated_at
            ],
        )
        .map_err(|error| HarnessError::Internal(format!("insert plan task: {error}")))?;
        Ok(())
    }

    fn list_plan_tasks(&self, run_id: &str) -> Result<Vec<PlanTask>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT id, run_id, plan_id, description, assigned_role, dependencies, required_tools,
                             expected_files, acceptance_criteria, risk_level, status, agent_id, result, error,
                             isolation, created_at, updated_at
                      FROM plan_tasks WHERE run_id = ?1 ORDER BY created_at ASC")
            .map_err(|error| HarnessError::Internal(format!("prepare plan tasks: {error}")))?;
        let rows = statement
            .query_map(params![run_id], row_to_plan_task)
            .map_err(|error| HarnessError::Internal(format!("list plan tasks: {error}")))?;
        let mut tasks = Vec::new();
        for row in rows {
            tasks.push(
                row.map_err(|error| HarnessError::Internal(format!("plan task row: {error}")))?,
            );
        }
        Ok(tasks)
    }

    fn set_plan_task_status(
        &self,
        plan_id: &str,
        task_id: &str,
        status: &str,
        agent_id: Option<&str>,
    ) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "UPDATE plan_tasks SET status = ?1, agent_id = COALESCE(?2, agent_id), updated_at = ?3
             WHERE plan_id = ?4 AND id = ?5",
            params![status, agent_id, now_millis(), plan_id, task_id],
        )
        .map_err(|error| HarnessError::Internal(format!("update plan task status: {error}")))?;
        Ok(())
    }

    fn set_plan_task_result(
        &self,
        plan_id: &str,
        task_id: &str,
        result: Option<&str>,
        error: Option<&str>,
    ) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "UPDATE plan_tasks SET result = ?1, error = ?2, updated_at = ?3
             WHERE plan_id = ?4 AND id = ?5",
            params![result, error, now_millis(), plan_id, task_id],
        )
        .map_err(|error| HarnessError::Internal(format!("update plan task result: {error}")))?;
        Ok(())
    }

    fn append_blackboard(&self, entry: &BlackboardEntry) -> Result<i64, HarnessError> {
        let refs = serde_json::to_string(&entry.refs).map_err(json_error)?;
        self.with_conn(|conn| {
            let seq = Self::seq_for(conn, "blackboard_entries", &entry.run_id)?;
            conn.execute(
                "INSERT INTO blackboard_entries
                    (run_id, seq, kind, source_agent, title, body, refs, confidence, parent_id, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
                params![
                    entry.run_id,
                    seq,
                    entry.kind,
                    entry.source_agent,
                    entry.title,
                    entry.body,
                    refs,
                    entry.confidence,
                    entry.parent_id,
                    entry.created_at
                ],
            )
            .map_err(|error| HarnessError::Internal(format!("insert blackboard: {error}")))?;
            Ok(conn.last_insert_rowid())
        })
    }

    fn list_blackboard(
        &self,
        run_id: &str,
        kind: Option<&str>,
    ) -> Result<Vec<BlackboardEntry>, HarnessError> {
        let conn = lock(&self.conn)?;
        let query = match kind {
            Some(_) => "SELECT id, run_id, seq, kind, source_agent, title, body, refs, confidence, parent_id, created_at
                        FROM blackboard_entries WHERE run_id = ?1 AND kind = ?2 ORDER BY seq ASC",
            None => "SELECT id, run_id, seq, kind, source_agent, title, body, refs, confidence, parent_id, created_at
                     FROM blackboard_entries WHERE run_id = ?1 ORDER BY seq ASC",
        };
        let mut statement = conn
            .prepare(query)
            .map_err(|error| HarnessError::Internal(format!("prepare blackboard: {error}")))?;
        let mapper = |row: &rusqlite::Row<'_>| -> rusqlite::Result<BlackboardEntry> {
            let refs: String = row.get(7)?;
            Ok(BlackboardEntry {
                id: row.get(0)?,
                run_id: row.get(1)?,
                seq: row.get(2)?,
                kind: row.get(3)?,
                source_agent: row.get(4)?,
                title: row.get(5)?,
                body: row.get(6)?,
                refs: serde_json::from_str(&refs).unwrap_or(Value::Null),
                confidence: row.get(8)?,
                parent_id: row.get(9)?,
                created_at: row.get(10)?,
            })
        };
        let rows = match kind {
            Some(kind) => statement.query_map(params![run_id, kind], mapper),
            None => statement.query_map(params![run_id], mapper),
        }
        .map_err(|error| HarnessError::Internal(format!("list blackboard: {error}")))?;
        let mut entries = Vec::new();
        for row in rows {
            entries.push(
                row.map_err(|error| HarnessError::Internal(format!("blackboard row: {error}")))?,
            );
        }
        Ok(entries)
    }

    fn append_audit(&self, report: &AuditReport) -> Result<i64, HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "INSERT INTO audit_reports (run_id, agent_id, payload, created_at) VALUES (?1, ?2, ?3, ?4)",
            params![
                report.run_id,
                report.agent_id,
                serde_json::to_string(&report.payload).map_err(json_error)?,
                report.created_at
            ],
        )
        .map_err(|error| HarnessError::Internal(format!("insert audit: {error}")))?;
        Ok(conn.last_insert_rowid())
    }

    fn list_audit(&self, run_id: &str) -> Result<Vec<AuditReport>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT id, run_id, agent_id, payload, created_at FROM audit_reports
                      WHERE run_id = ?1 ORDER BY id ASC")
            .map_err(|error| HarnessError::Internal(format!("prepare audit: {error}")))?;
        let rows = statement
            .query_map(params![run_id], |row| {
                let payload: String = row.get(3)?;
                Ok(AuditReport {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    agent_id: row.get(2)?,
                    payload: serde_json::from_str(&payload).unwrap_or(Value::Null),
                    created_at: row.get(4)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list audit: {error}")))?;
        let mut reports = Vec::new();
        for row in rows {
            reports.push(row.map_err(|error| HarnessError::Internal(format!("audit row: {error}")))?);
        }
        Ok(reports)
    }

    fn append_critic(&self, review: &CriticReview) -> Result<i64, HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "INSERT INTO critic_reviews (run_id, agent_id, cycle, payload, decision, created_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            params![
                review.run_id,
                review.agent_id,
                review.cycle,
                serde_json::to_string(&review.payload).map_err(json_error)?,
                review.decision,
                review.created_at
            ],
        )
        .map_err(|error| HarnessError::Internal(format!("insert critic: {error}")))?;
        Ok(conn.last_insert_rowid())
    }

    fn list_critic(&self, run_id: &str) -> Result<Vec<CriticReview>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT id, run_id, agent_id, cycle, payload, decision, created_at
                      FROM critic_reviews WHERE run_id = ?1 ORDER BY id ASC")
            .map_err(|error| HarnessError::Internal(format!("prepare critic: {error}")))?;
        let rows = statement
            .query_map(params![run_id], |row| {
                let payload: String = row.get(4)?;
                Ok(CriticReview {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    agent_id: row.get(2)?,
                    cycle: row.get(3)?,
                    payload: serde_json::from_str(&payload).unwrap_or(Value::Null),
                    decision: row.get(5)?,
                    created_at: row.get(6)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list critic: {error}")))?;
        let mut reviews = Vec::new();
        for row in rows {
            reviews.push(
                row.map_err(|error| HarnessError::Internal(format!("critic row: {error}")))?,
            );
        }
        Ok(reviews)
    }

    fn append_agent_message(&self, message: &AgentMessage) -> Result<i64, HarnessError> {
        let payload = serde_json::to_string(&message.payload).map_err(json_error)?;
        self.with_conn(|conn| {
            let seq = Self::seq_for(conn, "agent_messages", &message.run_id)?;
            conn.execute(
                "INSERT INTO agent_messages
                    (run_id, agent_id, seq, direction, kind, to_agent, payload, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
                params![
                    message.run_id,
                    message.agent_id,
                    seq,
                    message.direction,
                    message.kind,
                    message.to_agent,
                    payload,
                    message.created_at
                ],
            )
            .map_err(|error| HarnessError::Internal(format!("insert agent message: {error}")))?;
            Ok(conn.last_insert_rowid())
        })
    }

    fn list_agent_messages(&self, run_id: &str) -> Result<Vec<AgentMessage>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT id, run_id, agent_id, seq, direction, kind, to_agent, payload, created_at
                      FROM agent_messages WHERE run_id = ?1 ORDER BY id ASC")
            .map_err(|error| HarnessError::Internal(format!("prepare agent messages: {error}")))?;
        let rows = statement
            .query_map(params![run_id], |row| {
                let payload: String = row.get(7)?;
                Ok(AgentMessage {
                    id: row.get(0)?,
                    run_id: row.get(1)?,
                    agent_id: row.get(2)?,
                    seq: row.get(3)?,
                    direction: row.get(4)?,
                    kind: row.get(5)?,
                    to_agent: row.get(6)?,
                    payload: serde_json::from_str(&payload).unwrap_or(Value::Null),
                    created_at: row.get(8)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list agent messages: {error}")))?;
        let mut messages = Vec::new();
        for row in rows {
            messages.push(
                row.map_err(|error| HarnessError::Internal(format!("agent message row: {error}")))?,
            );
        }
        Ok(messages)
    }

    fn append_agent_turn(
        &self,
        run_id: &str,
        agent_id: &str,
        role: &str,
        content: &str,
    ) -> Result<i64, HarnessError> {
        let now = now_millis();
        self.with_conn(|conn| {
            let seq = Self::seq_for(conn, "messages", run_id)?;
            conn.execute(
                "INSERT INTO messages (run_id, seq, role, content, agent_id, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                params![run_id, seq, role, content, agent_id, now],
            )
            .map_err(|error| HarnessError::Internal(format!("insert agent turn: {error}")))?;
            Ok(conn.last_insert_rowid())
        })
    }

    fn record_agent_tool_call(
        &self,
        run_id: &str,
        agent_id: &str,
        tool: &str,
        args: &Value,
        status: &str,
        result: Option<&str>,
        error: Option<&str>,
        duration_ms: Option<i64>,
    ) -> Result<i64, HarnessError> {
        let now = now_millis();
        let args = serde_json::to_string(args).map_err(json_error)?;
        self.with_conn(|conn| {
            let seq = Self::seq_for(conn, "tool_calls", run_id)?;
            conn.execute(
                "INSERT INTO tool_calls
                    (run_id, seq, tool, args, status, result, error, duration_ms, agent_id, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
                params![
                    run_id,
                    seq,
                    tool,
                    args,
                    status,
                    result,
                    error,
                    duration_ms,
                    agent_id,
                    now
                ],
            )
            .map_err(|error| HarnessError::Internal(format!("insert agent tool call: {error}")))?;
            Ok(conn.last_insert_rowid())
        })
    }

    fn record_agent_usage(
        &self,
        run_id: &str,
        agent_id: &str,
        model: &str,
        prompt_tokens: i64,
        completion_tokens: i64,
    ) -> Result<i64, HarnessError> {
        let now = now_millis();
        self.with_conn(|conn| {
            let seq = Self::seq_for(conn, "usage", run_id)?;
            conn.execute(
                "INSERT INTO usage
                    (run_id, seq, model, prompt_tokens, completion_tokens, agent_id, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                params![
                    run_id,
                    seq,
                    model,
                    prompt_tokens,
                    completion_tokens,
                    agent_id,
                    now
                ],
            )
            .map_err(|error| HarnessError::Internal(format!("insert agent usage: {error}")))?;
            Ok(conn.last_insert_rowid())
        })
    }

    fn acquire_lock(
        &self,
        run_id: &str,
        task_id: &str,
        resource: &str,
    ) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "INSERT OR IGNORE INTO resource_locks (run_id, task_id, resource, created_at)
             VALUES (?1, ?2, ?3, ?4)",
            params![run_id, task_id, resource, now_millis()],
        )
        .map_err(|error| HarnessError::Internal(format!("acquire lock: {error}")))?;
        let owner: Option<String> = conn
            .query_row(
                "SELECT task_id FROM resource_locks WHERE run_id = ?1 AND resource = ?2",
                params![run_id, resource],
                |row| row.get(0),
            )
            .optional()
            .map_err(|error| HarnessError::Internal(format!("lock owner: {error}")))?;
        if owner.as_deref() != Some(task_id) {
            return Err(HarnessError::Permission(format!(
                "resource '{resource}' is locked by {}",
                owner.unwrap_or_default()
            )));
        }
        Ok(())
    }

    fn release_locks(&self, run_id: &str, task_id: &str) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "DELETE FROM resource_locks WHERE run_id = ?1 AND task_id = ?2",
            params![run_id, task_id],
        )
        .map_err(|error| HarnessError::Internal(format!("release locks: {error}")))?;
        Ok(())
    }

    fn list_locks(&self, run_id: &str) -> Result<Vec<ResourceLock>, HarnessError> {
        let conn = lock(&self.conn)?;
        let mut statement = conn
            .prepare("SELECT run_id, task_id, resource, created_at FROM resource_locks
                      WHERE run_id = ?1 ORDER BY resource ASC")
            .map_err(|error| HarnessError::Internal(format!("prepare locks: {error}")))?;
        let rows = statement
            .query_map(params![run_id], |row| {
                Ok(ResourceLock {
                    run_id: row.get(0)?,
                    task_id: row.get(1)?,
                    resource: row.get(2)?,
                    created_at: row.get(3)?,
                })
            })
            .map_err(|error| HarnessError::Internal(format!("list locks: {error}")))?;
        let mut locks = Vec::new();
        for row in rows {
            locks.push(row.map_err(|error| HarnessError::Internal(format!("lock row: {error}")))?);
        }
        Ok(locks)
    }

    fn release_run_locks(&self, run_id: &str) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "DELETE FROM resource_locks WHERE run_id = ?1",
            params![run_id],
        )
        .map_err(|error| HarnessError::Internal(format!("release run locks: {error}")))?;
        Ok(())
    }

    // --- stage 6: permission gate --------------------------------------

    fn create_permission(&self, permission: &PermissionRecord) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        let args = serde_json::to_string(&permission.args).map_err(json_error)?;
        conn.execute(
            "INSERT INTO permissions
                (id, run_id, agent_id, task_id, tool, args, capability, scope, reason,
                 status, decision, error, attempts, created_at, decided_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15)",
            params![
                permission.id,
                permission.run_id,
                permission.agent_id,
                permission.task_id,
                permission.tool,
                args,
                permission.capability,
                permission.scope,
                permission.reason,
                permission.status,
                permission.decision,
                permission.error,
                permission.attempts,
                permission.created_at,
                permission.decided_at
            ],
        )
        .map_err(|error| HarnessError::Internal(format!("create permission: {error}")))?;
        Ok(())
    }

    fn get_permission(&self, id: &str) -> Result<Option<PermissionRecord>, HarnessError> {
        self.with_conn(|conn| {
            conn.query_row(
                "SELECT id, run_id, agent_id, task_id, tool, args, capability, scope, reason,
                        status, decision, error, attempts, created_at, decided_at
                 FROM permissions WHERE id = ?1",
                params![id],
                row_to_permission,
            )
            .optional()
            .map_err(|error| HarnessError::Internal(format!("get permission: {error}")))
        })
    }

    fn list_permissions(&self, run_id: &str) -> Result<Vec<PermissionRecord>, HarnessError> {
        self.with_conn(|conn| {
            let mut statement = conn
                .prepare(
                    "SELECT id, run_id, agent_id, task_id, tool, args, capability, scope, reason,
                            status, decision, error, attempts, created_at, decided_at
                     FROM permissions WHERE run_id = ?1 ORDER BY created_at ASC",
                )
                .map_err(|error| {
                    HarnessError::Internal(format!("prepare permissions: {error}"))
                })?;
            let rows = statement
                .query_map(params![run_id], row_to_permission)
                .map_err(|error| {
                    HarnessError::Internal(format!("list permissions: {error}"))
                })?;
            let mut permissions = Vec::new();
            for row in rows {
                permissions.push(
                    row.map_err(|error| {
                        HarnessError::Internal(format!("permission row: {error}"))
                    })?,
                );
            }
            Ok(permissions)
        })
    }

    fn list_permissions_with_status(
        &self,
        status: &str,
    ) -> Result<Vec<PermissionRecord>, HarnessError> {
        self.with_conn(|conn| {
            let mut statement = conn
                .prepare(
                    "SELECT id, run_id, agent_id, task_id, tool, args, capability, scope, reason,
                            status, decision, error, attempts, created_at, decided_at
                     FROM permissions WHERE status = ?1 ORDER BY created_at ASC",
                )
                .map_err(|error| {
                    HarnessError::Internal(format!("prepare pending permissions: {error}"))
                })?;
            let rows = statement
                .query_map(params![status], row_to_permission)
                .map_err(|error| {
                    HarnessError::Internal(format!("list pending permissions: {error}"))
                })?;
            let mut permissions = Vec::new();
            for row in rows {
                permissions.push(
                    row.map_err(|error| {
                        HarnessError::Internal(format!("pending permission row: {error}"))
                    })?,
                );
            }
            Ok(permissions)
        })
    }

    fn decide_permission(
        &self,
        id: &str,
        status: &str,
        decision: Option<&str>,
        error: Option<&str>,
        attempts: i64,
    ) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "UPDATE permissions
             SET status = ?2, decision = ?3, error = ?4, attempts = ?5, decided_at = ?6
             WHERE id = ?1",
            params![id, status, decision, error, attempts, now_millis()],
        )
        .map_err(|error| HarnessError::Internal(format!("decide permission: {error}")))?;
        Ok(())
    }

    fn add_permission_grant(&self, grant: &PermissionGrant) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute(
            "INSERT OR REPLACE INTO permission_grants
                (id, capability, tool, args_fingerprint, scope, created_at, expires_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![
                grant.id,
                grant.capability,
                grant.tool,
                grant.args_fingerprint,
                grant.scope,
                grant.created_at,
                grant.expires_at
            ],
        )
        .map_err(|error| HarnessError::Internal(format!("add permission grant: {error}")))?;
        Ok(())
    }

    fn list_permission_grants(&self) -> Result<Vec<PermissionGrant>, HarnessError> {
        self.with_conn(|conn| {
            let mut statement = conn
                .prepare(
                    "SELECT id, capability, tool, args_fingerprint, scope, created_at, expires_at
                     FROM permission_grants ORDER BY created_at ASC",
                )
                .map_err(|error| {
                    HarnessError::Internal(format!("prepare permission grants: {error}"))
                })?;
            let rows = statement
                .query_map([], |row| {
                    Ok(PermissionGrant {
                        id: row.get(0)?,
                        capability: row.get(1)?,
                        tool: row.get(2)?,
                        args_fingerprint: row.get(3)?,
                        scope: row.get(4)?,
                        created_at: row.get(5)?,
                        expires_at: row.get(6)?,
                    })
                })
                .map_err(|error| {
                    HarnessError::Internal(format!("list permission grants: {error}"))
                })?;
            let mut grants = Vec::new();
            for row in rows {
                grants.push(
                    row.map_err(|error| {
                        HarnessError::Internal(format!("permission grant row: {error}"))
                    })?,
                );
            }
            Ok(grants)
        })
    }

    fn revoke_permission_grant(&self, id: &str) -> Result<(), HarnessError> {
        let conn = lock(&self.conn)?;
        conn.execute("DELETE FROM permission_grants WHERE id = ?1", params![id])
            .map_err(|error| HarnessError::Internal(format!("revoke permission grant: {error}")))?;
        Ok(())
    }
}

impl SqliteStorage {
    /// Allocate the next per-run sequence number while the caller already holds
    /// the connection lock, so concurrent writers can never pick the same seq.
    fn seq_for(conn: &Connection, table: &str, run_id: &str) -> Result<i64, HarnessError> {
        let query = format!("SELECT COALESCE(MAX(seq), 0) + 1 FROM {table} WHERE run_id = ?1");
        conn.query_row(&query, params![run_id], |row| row.get(0))
            .map_err(|error| HarnessError::Internal(format!("next seq {table}: {error}")))
    }

    /// Run `operation` with the connection lock held for its whole duration.
    fn with_conn<T>(
        &self,
        operation: impl FnOnce(&Connection) -> Result<T, HarnessError>,
    ) -> Result<T, HarnessError> {
        let conn = lock(&self.conn)?;
        operation(&conn)
    }
}

fn row_to_permission(row: &rusqlite::Row<'_>) -> rusqlite::Result<PermissionRecord> {
    let args: String = row.get(5)?;
    Ok(PermissionRecord {
        id: row.get(0)?,
        run_id: row.get(1)?,
        agent_id: row.get(2)?,
        task_id: row.get(3)?,
        tool: row.get(4)?,
        args: serde_json::from_str(&args).unwrap_or(Value::Null),
        capability: row.get(6)?,
        scope: row.get(7)?,
        reason: row.get(8)?,
        status: row.get(9)?,
        decision: row.get(10)?,
        error: row.get(11)?,
        attempts: row.get(12)?,
        created_at: row.get(13)?,
        decided_at: row.get(14)?,
    })
}

fn row_to_run(row: &rusqlite::Row<'_>) -> rusqlite::Result<Run> {
    let agents: String = row.get(5)?;
    let budgets: String = row.get(6)?;
    let metadata: String = row.get(7)?;
    let result: Option<String> = row.get(8)?;
    Ok(Run {
        id: row.get(0)?,
        status: row.get(1)?,
        task: row.get(2)?,
        plan: row.get(3)?,
        model: row.get(4)?,
        agents: serde_json::from_str(&agents).unwrap_or(Value::Null),
        budgets: serde_json::from_str(&budgets).unwrap_or(Value::Null),
        metadata: serde_json::from_str(&metadata).unwrap_or(Value::Null),
        result: result
            .and_then(|value| serde_json::from_str(&value).ok())
            .unwrap_or(Value::Null),
        created_at: row.get(9)?,
        updated_at: row.get(10)?,
    })
}

fn lock(conn: &Mutex<Connection>) -> Result<std::sync::MutexGuard<'_, Connection>, HarnessError> {
    conn.lock()
        .map_err(|_| HarnessError::Internal("sqlite mutex poisoned".into()))
}

fn json_error(error: serde_json::Error) -> HarnessError {
    HarnessError::Internal(format!("json: {error}"))
}

pub(crate) fn now_millis() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis() as i64)
        .unwrap_or(0)
}

fn row_to_agent(row: &rusqlite::Row<'_>) -> rusqlite::Result<AgentRecord> {
    let metadata: String = row.get(7)?;
    let result: Option<String> = row.get(8)?;
    Ok(AgentRecord {
        id: row.get(0)?,
        run_id: row.get(1)?,
        role: row.get(2)?,
        model: row.get(3)?,
        status: row.get(4)?,
        parent_id: row.get(5)?,
        task_id: row.get(6)?,
        metadata: serde_json::from_str(&metadata).unwrap_or(Value::Null),
        result: result
            .and_then(|value| serde_json::from_str(&value).ok())
            .unwrap_or(Value::Null),
        created_at: row.get(9)?,
        updated_at: row.get(10)?,
    })
}

fn row_to_plan_task(row: &rusqlite::Row<'_>) -> rusqlite::Result<PlanTask> {
    let dependencies: String = row.get(5)?;
    let required_tools: String = row.get(6)?;
    let expected_files: String = row.get(7)?;
    let acceptance_criteria: String = row.get(8)?;
    Ok(PlanTask {
        id: row.get(0)?,
        run_id: row.get(1)?,
        plan_id: row.get(2)?,
        description: row.get(3)?,
        assigned_role: row.get(4)?,
        dependencies: serde_json::from_str(&dependencies).unwrap_or(Value::Null),
        required_tools: serde_json::from_str(&required_tools).unwrap_or(Value::Null),
        expected_files: serde_json::from_str(&expected_files).unwrap_or(Value::Null),
        acceptance_criteria: serde_json::from_str(&acceptance_criteria).unwrap_or(Value::Null),
        risk_level: row.get(9)?,
        status: row.get(10)?,
        agent_id: row.get(11)?,
        result: row.get(12)?,
        error: row.get(13)?,
        isolation: row.get(14)?,
        created_at: row.get(15)?,
        updated_at: row.get(16)?,
    })
}
