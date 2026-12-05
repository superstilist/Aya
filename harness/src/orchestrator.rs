//! Multi-agent orchestration.
//!
//! One explicit phase state machine ([`Phase`], [`OrchestrationState`]) drives
//! planning, parallel research, dependency-aware parallel execution, independent
//! audit, critic review and aggregation. Agents share exactly one runtime
//! ([`crate::agent::AgentRuntime`]) and communicate only through the
//! [`crate::blackboard::Blackboard`] plus persisted agent messages.

use std::collections::HashSet;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use tokio::task::JoinSet;
use uuid::Uuid;

use crate::agent::{AgentOutcome, AgentProfile, AgentRole, AgentRuntime};
use crate::blackboard::Blackboard;
use crate::config::HarnessConfig;
use crate::error::HarnessError;
use crate::git::{GitEngine, GitOp, GitPolicy};
use crate::permission::PermissionGate;
use crate::storage::{
    now_millis, AgentRecord, AuditReport, CriticReview, PlanRecord, PlanTask, Storage,
};
use crate::tools::{Registry, ToolPolicy};
use crate::worktree::{Worktree, WorktreeManager};

// ---------------------------------------------------------------------------
// Phase state machine
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Phase {
    Planning,
    Researching,
    Executing,
    Auditing,
    Reviewing,
    Aggregating,
    Completed,
    Failed,
}

impl Phase {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Planning => "planning",
            Self::Researching => "researching",
            Self::Executing => "executing",
            Self::Auditing => "auditing",
            Self::Reviewing => "reviewing",
            Self::Aggregating => "aggregating",
            Self::Completed => "completed",
            Self::Failed => "failed",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "planning" => Some(Self::Planning),
            "researching" => Some(Self::Researching),
            "executing" => Some(Self::Executing),
            "auditing" => Some(Self::Auditing),
            "reviewing" => Some(Self::Reviewing),
            "aggregating" => Some(Self::Aggregating),
            "completed" => Some(Self::Completed),
            "failed" => Some(Self::Failed),
            _ => None,
        }
    }

    /// Pure transition function: the machine has no hidden edges.
    pub fn next(self) -> Self {
        match self {
            Self::Planning => Self::Researching,
            Self::Researching => Self::Executing,
            Self::Executing => Self::Auditing,
            Self::Auditing => Self::Reviewing,
            Self::Reviewing => Self::Aggregating,
            Self::Aggregating => Self::Completed,
            Self::Completed => Self::Completed,
            Self::Failed => Self::Failed,
        }
    }

    pub fn is_terminal(self) -> bool {
        matches!(self, Self::Completed | Self::Failed)
    }
}

/// Per-run orchestration state, persisted in `runs.metadata.orchestration`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OrchestrationState {
    pub phase: String,
    pub cycle: u32,
    pub plan_version: i64,
    pub updated_at: i64,
}

impl Default for OrchestrationState {
    fn default() -> Self {
        Self {
            phase: Phase::Planning.as_str().to_string(),
            cycle: 0,
            plan_version: 0,
            updated_at: now_millis(),
        }
    }
}

impl OrchestrationState {
    fn load(storage: &dyn Storage, run_id: &str) -> Result<Option<Self>, HarnessError> {
        let Some(run) = storage.get_run(run_id)? else {
            return Ok(None);
        };
        let value = run
            .metadata
            .get("orchestration")
            .cloned()
            .unwrap_or(Value::Null);
        Ok(serde_json::from_value(value).ok())
    }

    fn save(&self, storage: &dyn Storage, run_id: &str) -> Result<(), HarnessError> {
        storage.set_run_metadata(run_id, &json!({ "orchestration": self }))
    }
}

#[derive(Debug, Clone)]
enum Transition {
    Advance,
    Rework { cycle: u32 },
}

// ---------------------------------------------------------------------------
// Plan schema
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RiskLevel {
    Low,
    Medium,
    High,
}

impl RiskLevel {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Low => "low",
            Self::Medium => "medium",
            Self::High => "high",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Isolation {
    Shared,
    Worktree,
}

impl Isolation {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Shared => "shared",
            Self::Worktree => "worktree",
        }
    }
}

#[derive(Debug, Clone)]
pub struct PlanTaskSpec {
    pub task_id: String,
    pub description: String,
    pub assigned_role: AgentRole,
    pub dependencies: Vec<String>,
    pub required_tools: Vec<String>,
    pub expected_files: Vec<String>,
    pub acceptance_criteria: Vec<String>,
    pub risk_level: RiskLevel,
    pub isolation: Isolation,
    pub status: String,
}

#[derive(Debug, Clone)]
pub struct ResearchSpec {
    pub id: String,
    pub question: String,
    pub assigned_role: AgentRole,
}

#[derive(Debug, Clone)]
pub struct PlanSpec {
    pub goal: String,
    pub research: Vec<ResearchSpec>,
    pub tasks: Vec<PlanTaskSpec>,
}

impl PlanSpec {
    /// Validate the planner's structured JSON. Structural problems are fatal for
    /// the plan; the caller decides how many attempts to allow.
    pub fn parse(value: &Value) -> Result<Self, String> {
        let goal = value["goal"]
            .as_str()
            .map(str::trim)
            .filter(|goal| !goal.is_empty())
            .ok_or("missing non-empty string field 'goal'")?
            .to_string();

        let mut research = Vec::new();
        if let Some(items) = value["research"].as_array() {
            for (index, item) in items.iter().enumerate() {
                let id = item["id"]
                    .as_str()
                    .map(str::trim)
                    .filter(|id| !id.is_empty())
                    .map(str::to_string)
                    .unwrap_or_else(|| format!("r{}", index + 1));
                let question = item["question"]
                    .as_str()
                    .map(str::trim)
                    .filter(|question| !question.is_empty())
                    .ok_or_else(|| format!("research {id}: missing non-empty 'question'"))?
                    .to_string();
                let assigned_role = item["assigned_role"]
                    .as_str()
                    .and_then(AgentRole::parse)
                    .unwrap_or(AgentRole::Researcher);
                research.push(ResearchSpec {
                    id,
                    question,
                    assigned_role,
                });
            }
        }

        let items = value["tasks"]
            .as_array()
            .ok_or("missing array field 'tasks'")?;
        if items.is_empty() {
            return Err("plan must contain at least one task".into());
        }

        let mut tasks = Vec::new();
        let mut seen = HashSet::new();
        for (index, item) in items.iter().enumerate() {
            let task_id = item["task_id"]
                .as_str()
                .map(str::trim)
                .filter(|id| !id.is_empty())
                .ok_or_else(|| format!("task {index}: missing non-empty 'task_id'"))?
                .to_string();
            if !valid_task_id(&task_id) {
                return Err(format!(
                    "task_id '{task_id}' must contain only letters, digits, '_', '.', '-'"
                ));
            }
            if !seen.insert(task_id.clone()) {
                return Err(format!("duplicate task_id '{task_id}'"));
            }
            let description = item["description"]
                .as_str()
                .map(str::trim)
                .filter(|value| !value.is_empty())
                .ok_or_else(|| format!("task {task_id}: missing non-empty 'description'"))?
                .to_string();
            let assigned_role = item["assigned_role"]
                .as_str()
                .and_then(AgentRole::parse)
                .ok_or_else(|| {
                    format!(
                        "task {task_id}: invalid 'assigned_role' (expected planner|brainstormer|researcher|executor|auditor|critic)"
                    )
                })?;
            let dependencies = string_array(&item["dependencies"]);
            if dependencies.contains(&task_id) {
                return Err(format!("task {task_id} depends on itself"));
            }
            let required_tools = string_array(&item["required_tools"]);
            let expected_files = string_array(&item["expected_files"]);
            for file in &expected_files {
                validate_repo_path(file).map_err(|error| format!("task {task_id}: {error}"))?;
            }
            let acceptance_criteria = string_array(&item["acceptance_criteria"]);
            if acceptance_criteria.is_empty() {
                return Err(format!(
                    "task {task_id}: at least one acceptance criterion is required"
                ));
            }
            let risk_level = match item["risk_level"]
                .as_str()
                .unwrap_or("low")
                .to_ascii_lowercase()
                .as_str()
            {
                "low" => RiskLevel::Low,
                "medium" | "moderate" => RiskLevel::Medium,
                "high" | "critical" => RiskLevel::High,
                other => return Err(format!("task {task_id}: invalid risk_level '{other}'")),
            };
            let isolation = match item["isolation"]
                .as_str()
                .unwrap_or("shared")
                .to_ascii_lowercase()
                .as_str()
            {
                "shared" => Isolation::Shared,
                "worktree" | "worktrees" => Isolation::Worktree,
                other => return Err(format!("task {task_id}: invalid isolation '{other}'")),
            };
            tasks.push(PlanTaskSpec {
                task_id,
                description,
                assigned_role,
                dependencies,
                required_tools,
                expected_files,
                acceptance_criteria,
                risk_level,
                isolation,
                status: "pending".into(),
            });
        }

        let ids: HashSet<&str> = tasks.iter().map(|task| task.task_id.as_str()).collect();
        for task in &tasks {
            for dependency in &task.dependencies {
                if !ids.contains(dependency.as_str()) {
                    return Err(format!(
                        "task {} depends on unknown task {}",
                        task.task_id, dependency
                    ));
                }
            }
        }
        if let Some(cycle) = detect_cycle(&tasks) {
            return Err(format!("dependency cycle detected at task {cycle}"));
        }
        Ok(PlanSpec {
            goal,
            research,
            tasks,
        })
    }

    fn to_payload(&self) -> Value {
        json!({
            "goal": self.goal,
            "research": self.research.iter().map(|item| json!({
                "id": item.id,
                "question": item.question,
                "assigned_role": item.assigned_role.as_str(),
            })).collect::<Vec<_>>(),
            "tasks": self.tasks.iter().map(|task| json!({
                "task_id": task.task_id,
                "description": task.description,
                "assigned_role": task.assigned_role.as_str(),
                "dependencies": task.dependencies,
                "required_tools": task.required_tools,
                "expected_files": task.expected_files,
                "acceptance_criteria": task.acceptance_criteria,
                "risk_level": task.risk_level.as_str(),
                "isolation": task.isolation.as_str(),
            })).collect::<Vec<_>>(),
        })
    }
}

fn valid_task_id(value: &str) -> bool {
    !value.is_empty()
        && value
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '.' || ch == '-')
}

fn validate_repo_path(path: &str) -> Result<(), String> {
    let trimmed = path.trim();
    if trimmed.is_empty() {
        return Err("expected_files entries must not be empty".into());
    }
    if trimmed.starts_with('/') || trimmed.contains("..") {
        return Err(format!("path '{trimmed}' must stay inside the repository"));
    }
    Ok(())
}

fn string_array(value: &Value) -> Vec<String> {
    value
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str().map(str::trim).filter(|item| !item.is_empty()))
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

/// Kahn's algorithm; returns the first task id that could not be scheduled.
fn detect_cycle(tasks: &[PlanTaskSpec]) -> Option<String> {
    let mut remaining: HashSet<&str> = tasks.iter().map(|task| task.task_id.as_str()).collect();
    loop {
        let ready: Vec<&str> = remaining
            .iter()
            .copied()
            .filter(|id| {
                let task = tasks.iter().find(|task| task.task_id == *id).unwrap();
                task.dependencies.iter().all(|dep| !remaining.contains(dep.as_str()))
            })
            .collect();
        if ready.is_empty() {
            return remaining.iter().copied().map(str::to_string).next();
        }
        for id in ready {
            remaining.remove(id);
        }
        if remaining.is_empty() {
            return None;
        }
    }
}

/// Pull a JSON object out of a model reply (fenced block preferred).
///
/// `<tool>...</tool>` blocks are stripped first: a tool call's `<args>{...}`
/// is not the agent's answer, and treating it as one silently produces an
/// empty audit/plan payload.
pub fn extract_json(text: &str) -> Option<Value> {
    let mut search = text;
    while let Some(index) = search.find("```") {
        let after = &search[index + 3..];
        let after = after.strip_prefix("json").unwrap_or(after);
        let Some(end) = after.find("```") else {
            break;
        };
        let block = after[..end].trim();
        if let Ok(value) = serde_json::from_str::<Value>(block) {
            return Some(value);
        }
        search = &after[end + 3..];
    }
    let stripped = strip_tool_blocks(text);
    let start = stripped.find('{')?;
    let end = stripped.rfind('}')?;
    if end > start {
        serde_json::from_str(&stripped[start..=end]).ok()
    } else {
        None
    }
}

/// Remove `<tool>...</tool>` spans, keeping everything else.
fn strip_tool_blocks(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(start) = rest.find("<tool") {
        out.push_str(&rest[..start]);
        let after = &rest[start..];
        match after.find("</tool>") {
            Some(end) => rest = &after[end + 7..],
            None => {
                rest = "";
                break;
            }
        }
    }
    out.push_str(rest);
    out
}

// ---------------------------------------------------------------------------
// Role payloads
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Deserialize)]
pub struct AuditPayload {
    #[serde(default)]
    pub plan_adherence: f64,
    #[serde(default)]
    pub score: i64,
    #[serde(default)]
    pub bad: Vec<String>,
    #[serde(default)]
    pub missing_requirements: Vec<String>,
    #[serde(default)]
    pub unexpected_changes: Vec<String>,
    #[serde(default)]
    pub test_results: Vec<Value>,
    #[serde(default)]
    pub evidence: Vec<String>,
    #[serde(default)]
    pub recommendations: Vec<String>,
    #[serde(default)]
    pub objective: Value,
    #[serde(default)]
    pub model_score: Option<i64>,
}

impl AuditPayload {
    fn unparseable(reason: &str) -> Self {
        Self {
            plan_adherence: 0.0,
            score: 0,
            bad: vec![format!("auditor output could not be parsed: {reason}")],
            missing_requirements: vec![],
            unexpected_changes: vec![],
            test_results: vec![],
            evidence: vec![],
            recommendations: vec!["re-run the audit with strict JSON output".into()],
            objective: Value::Null,
            model_score: None,
        }
    }

    fn to_value(&self) -> Value {
        json!({
            "plan_adherence": self.plan_adherence,
            "score": self.score,
            "bad": self.bad,
            "missing_requirements": self.missing_requirements,
            "unexpected_changes": self.unexpected_changes,
            "test_results": self.test_results,
            "evidence": self.evidence,
            "recommendations": self.recommendations,
            "objective": self.objective,
            "model_score": self.model_score,
        })
    }
}

#[derive(Debug, Clone, Deserialize)]
pub struct CriticPayload {
    #[serde(default)]
    pub decision: String,
    #[serde(default)]
    pub reasons: Vec<String>,
    #[serde(default)]
    pub issues: Vec<String>,
}

// ---------------------------------------------------------------------------
// Orchestrator
// ---------------------------------------------------------------------------

struct TaskExecution {
    task_id: String,
    outcome: Result<AgentOutcome, HarnessError>,
    worktree: Option<Worktree>,
}

pub struct Orchestrator {
    storage: Arc<dyn Storage>,
    runtime: AgentRuntime,
    registry: Arc<Registry>,
    config: Arc<HarnessConfig>,
    worktrees: WorktreeManager,
}

impl Orchestrator {
    pub fn new(
        storage: Arc<dyn Storage>,
        runtime: AgentRuntime,
        registry: Arc<Registry>,
        config: Arc<HarnessConfig>,
    ) -> Self {
        let worktrees = WorktreeManager::new(config.repo_dir.clone(), config.data_dir.clone());
        Self {
            storage,
            runtime,
            registry,
            config,
            worktrees,
        }
    }

    pub fn runtime(&self) -> &AgentRuntime {
        &self.runtime
    }

    /// Stage 6: attach the dynamic permission gate to the shared runtime.
    pub fn set_permission_gate(&mut self, gate: Arc<PermissionGate>) {
        self.runtime = self.runtime.clone().with_permission_gate(gate);
    }

    pub fn worktrees(&self) -> &WorktreeManager {
        &self.worktrees
    }

    // -- top level ---------------------------------------------------------

    /// Drive a run through the phase machine. Safe to call again after a
    /// restart: completed phases and tasks are reused, never repeated.
    pub async fn drive(
        self: Arc<Self>,
        run_id: &str,
        cancelled: Arc<AtomicBool>,
    ) -> Result<Value, HarnessError> {
        let run = self
            .storage
            .get_run(run_id)?
            .ok_or_else(|| HarnessError::NotFound(format!("run {run_id} not found")))?;
        if matches!(run.status.as_str(), "done" | "broken" | "cancelled") {
            return Ok(run.result);
        }
        let mut state = OrchestrationState::load(self.storage.as_ref(), run_id)?.unwrap_or_default();
        if let Some(phase) = Phase::parse(&state.phase) {
            if phase.is_terminal() {
                return Ok(run.result);
            }
        }
        self.storage.set_run_status(run_id, "running")?;
        self.storage.append_event(
            run_id,
            "run.started",
            &json!({"goal": run.task, "resume": state.updated_at > 0}),
        )?;

        let result = self
            .clone()
            .run_phases(run_id, &run.task, &mut state, cancelled)
            .await;
        match result {
            Ok(value) => Ok(value),
            Err(error) => {
                self.finish_with_error(run_id, &mut state, &error).await?;
                Err(error)
            }
        }
    }

    async fn run_phases(
        self: Arc<Self>,
        run_id: &str,
        goal: &str,
        state: &mut OrchestrationState,
        cancelled: Arc<AtomicBool>,
    ) -> Result<Value, HarnessError> {
        loop {
            if cancelled.load(Ordering::Relaxed) {
                return Err(HarnessError::Cancelled("run cancelled by user".into()));
            }
            let phase = Phase::parse(&state.phase)
                .ok_or_else(|| HarnessError::Internal(format!("unknown phase {}", state.phase)))?;
            if phase.is_terminal() {
                break;
            }
            let transition = match phase {
                Phase::Planning => {
                    self.clone()
                        .phase_planning(run_id, goal, state, cancelled.clone())
                        .await?
                }
                Phase::Researching => {
                    self.clone()
                        .phase_researching(run_id, goal, state, cancelled.clone())
                        .await?
                }
                Phase::Executing => {
                    self.clone()
                        .phase_executing(run_id, goal, state, cancelled.clone())
                        .await?
                }
                Phase::Auditing => {
                    self.clone()
                        .phase_auditing(run_id, goal, state, cancelled.clone())
                        .await?
                }
                Phase::Reviewing => {
                    self.clone()
                        .phase_reviewing(run_id, goal, state, cancelled.clone())
                        .await?
                }
                Phase::Aggregating => {
                    self.clone().phase_aggregating(run_id, goal, state).await?
                }
                Phase::Completed | Phase::Failed => break,
            };
            match transition {
                Transition::Advance => {
                    let next = phase.next();
                    state.phase = next.as_str().to_string();
                    state.updated_at = now_millis();
                    state.save(self.storage.as_ref(), run_id)?;
                    self.storage.append_event(
                        run_id,
                        "orchestration.phase",
                        &json!({"phase": next.as_str(), "cycle": state.cycle}),
                    )?;
                }
                Transition::Rework { cycle } => {
                    let version = self.create_rework_plan(run_id, goal, cycle)?;
                    state.cycle = cycle;
                    state.plan_version = version;
                    state.phase = Phase::Executing.as_str().to_string();
                    state.updated_at = now_millis();
                    state.save(self.storage.as_ref(), run_id)?;
                    // Plan changes are always a separate audit event.
                    self.storage.append_event(
                        run_id,
                        "plan.updated",
                        &json!({
                            "version": version,
                            "cycle": cycle,
                            "reason": "critic requested rework",
                        }),
                    )?;
                    self.storage.append_event(
                        run_id,
                        "orchestration.phase",
                        &json!({"phase": Phase::Executing.as_str(), "cycle": cycle}),
                    )?;
                }
            }
        }
        self.storage
            .get_run(run_id)?
            .map(|run| run.result)
            .ok_or_else(|| HarnessError::NotFound(format!("run {run_id} not found")))
    }

    async fn finish_with_error(
        &self,
        run_id: &str,
        state: &mut OrchestrationState,
        error: &HarnessError,
    ) -> Result<(), HarnessError> {
        if matches!(error, HarnessError::Cancelled(_)) {
            self.storage
                .set_run_result(run_id, &json!({"error": error.to_string()}))?;
            self.storage.set_run_status(run_id, "cancelled")?;
            self.storage.append_event(
                run_id,
                "run.cancelled",
                &json!({"reason": error.to_string()}),
            )?;
        } else {
            state.phase = Phase::Failed.as_str().to_string();
            state.updated_at = now_millis();
            state.save(self.storage.as_ref(), run_id)?;
            self.storage
                .set_run_result(run_id, &json!({"error": error.to_string()}))?;
            self.storage.set_run_status(run_id, "broken")?;
            self.storage.append_event(
                run_id,
                "run.broken",
                &json!({"error": error.to_string()}),
            )?;
        }
        let _ = self.storage.release_run_locks(run_id);
        self.worktrees.remove_run(run_id);
        Ok(())
    }

    // -- planning ----------------------------------------------------------

    async fn phase_planning(
        self: Arc<Self>,
        run_id: &str,
        goal: &str,
        state: &mut OrchestrationState,
        cancelled: Arc<AtomicBool>,
    ) -> Result<Transition, HarnessError> {
        if let Some(plan) = self.storage.latest_plan(run_id)? {
            state.plan_version = plan.version;
            state.save(self.storage.as_ref(), run_id)?;
            self.storage
                .append_event(run_id, "plan.reused", &json!({"version": plan.version}))?;
            return Ok(Transition::Advance);
        }

        let agent = match self.find_agent(run_id, AgentRole::Planner, None)? {
            Some(agent) => agent,
            None => self.create_agent(run_id, AgentRole::Planner, None, "planning")?,
        };
        let context = Blackboard::new(self.storage.as_ref(), run_id).context()?;
        let repo = self.repo_summary();
        let mut feedback = String::new();
        let mut last_problem = String::from("no JSON plan returned");

        for attempt in 1..=2u32 {
            if cancelled.load(Ordering::Relaxed) {
                return Err(HarnessError::Cancelled("run cancelled by user".into()));
            }
            if !feedback.is_empty() {
                self.storage
                    .append_agent_turn(run_id, &agent.id, "user", &feedback)?;
            }
            let profile = self.profile_for(
                AgentRole::Planner,
                self.config.repo_dir.clone(),
                self.config.timeout_for_role("planner"),
                self.policy_for(AgentRole::Planner),
            );
            let task = format!(
                "{PLANNER_PROMPT}\n\n## Goal\n{goal}\n\n## Repository\n{repo}\n\n\
                 ## Shared blackboard\n{context}\n\n\
                 Return exactly one JSON object and nothing else.",
            );
            let outcome = self
                .run_agent(run_id, &agent, profile, &task, cancelled.clone())
                .await?;
            match extract_json(&outcome.text) {
                Some(value) => match PlanSpec::parse(&value) {
                    Ok(spec) => {
                        let plan = self.persist_plan(run_id, goal, &spec, 1)?;
                        let version = plan.version;
                        state.plan_version = version;
                        state.save(self.storage.as_ref(), run_id)?;
                        let blackboard = Blackboard::new(self.storage.as_ref(), run_id);
                        blackboard.write(
                            "decision",
                            &agent.id,
                            format!("plan v{version} adopted"),
                            format!(
                                "goal: {}\ntasks: {}\nresearch: {}",
                                spec.goal,
                                spec.tasks.len(),
                                spec.research.len()
                            ),
                            spec.tasks
                                .iter()
                                .map(|task| task.task_id.clone())
                                .collect(),
                            "high",
                            None,
                        )?;
                        self.storage.append_event(
                            run_id,
                            "plan.created",
                            &json!({
                                "version": version,
                                "tasks": spec.tasks.len(),
                                "research": spec.research.len(),
                                "agent_id": agent.id,
                            }),
                        )?;
                        return Ok(Transition::Advance);
                    }
                    Err(problem) => {
                        last_problem = problem.clone();
                        feedback = format!(
                            "Your plan was rejected: {problem}. Return only the corrected JSON object."
                        );
                    }
                },
                None => {
                    last_problem = "no JSON object found in the planner reply".to_string();
                    feedback = "Return exactly one JSON object with keys goal, research, tasks. No prose.".into();
                }
            }
            tracing::warn!("planner attempt {attempt} rejected: {last_problem}");
        }
        Err(HarnessError::Execution(format!(
            "planner did not produce a valid plan: {last_problem}"
        )))
    }

    fn persist_plan(
        &self,
        run_id: &str,
        goal: &str,
        spec: &PlanSpec,
        version: i64,
    ) -> Result<PlanRecord, HarnessError> {
        let plan = PlanRecord {
            id: format!("plan_{}", Uuid::new_v4().simple()),
            run_id: run_id.to_string(),
            version,
            goal: goal.to_string(),
            payload: spec.to_payload(),
            status: "active".into(),
            created_at: now_millis(),
        };
        self.storage.create_plan(&plan)?;
        for task in &spec.tasks {
            self.storage.create_plan_task(&plan_task_record(run_id, &plan.id, task))?;
        }
        Ok(plan)
    }

    // -- research ----------------------------------------------------------

    async fn phase_researching(
        self: Arc<Self>,
        run_id: &str,
        goal: &str,
        _state: &mut OrchestrationState,
        cancelled: Arc<AtomicBool>,
    ) -> Result<Transition, HarnessError> {
        let Some(plan) = self.storage.latest_plan(run_id)? else {
            return Ok(Transition::Advance);
        };
        let research = research_specs(&plan.payload);
        let brainstorm = plan.payload["brainstorm"].as_bool().unwrap_or(true);
        if research.is_empty() && !brainstorm {
            return Ok(Transition::Advance);
        }
        let context = Blackboard::new(self.storage.as_ref(), run_id).context()?;
        let mut set: JoinSet<(String, Result<AgentOutcome, HarnessError>)> = JoinSet::new();

        for item in research {
            let orch = self.clone();
            let cancelled = cancelled.clone();
            let context = context.clone();
            let question = item.question.clone();
            let role = item.assigned_role;
            let research_id = item.id.clone();
            let run_id_owned = run_id.to_string();
            set.spawn(async move {
                let result = orch
                    .run_researcher(
                        &run_id_owned,
                        &research_id,
                        role,
                        &question,
                        &context,
                        cancelled,
                    )
                    .await;
                (research_id, result)
            });
        }
        if brainstorm {
            let orch = self.clone();
            let cancelled = cancelled.clone();
            let context = context.clone();
            let goal = goal.to_string();
            let run_id_owned = run_id.to_string();
            set.spawn(async move {
                let result = orch
                    .run_brainstormer(&run_id_owned, &goal, &context, cancelled)
                    .await;
                ("brainstorm".to_string(), result)
            });
        }

        while let Some(joined) = set.join_next().await {
            let (id, result) = joined
                .map_err(|error| HarnessError::Internal(format!("research join: {error}")))?;
            match result {
                Ok(outcome) => {
                    let blackboard = Blackboard::new(self.storage.as_ref(), run_id);
                    let _ = blackboard.write(
                        "finding",
                        &outcome.agent_id,
                        &id,
                        &outcome.text,
                        vec![],
                        "medium",
                        None,
                    );
                    self.storage.append_event(
                        run_id,
                        "research.done",
                        &json!({"id": id, "agent_id": outcome.agent_id}),
                    )?;
                }
                Err(error) => {
                    // Failure isolation: one bad researcher must not kill the run.
                    self.storage.append_event(
                        run_id,
                        "research.failed",
                        &json!({"id": id, "error": error.to_string()}),
                    )?;
                }
            }
        }
        Ok(Transition::Advance)
    }

    async fn run_researcher(
        &self,
        run_id: &str,
        research_id: &str,
        role: AgentRole,
        question: &str,
        context: &str,
        cancelled: Arc<AtomicBool>,
    ) -> Result<AgentOutcome, HarnessError> {
        let agent = self.create_agent(run_id, role, Some(research_id), research_id)?;
        self.send_message(
            run_id,
            "planner",
            &agent.id,
            "task_assignment",
            &json!({"research_id": research_id, "question": question}),
        )?;
        let profile = self.profile_for(
            role,
            self.config.repo_dir.clone(),
            self.config.timeout_for_role(role.as_str()),
            self.policy_for(role),
        );
        let task = format!(
            "{RESEARCHER_PROMPT}\n\n## Research question\n{question}\n\n\
             ## Shared blackboard\n{context}\n\n\
             Answer with concrete file/line evidence."
        );
        let outcome = self
            .run_agent(run_id, &agent, profile, &task, cancelled)
            .await?;
        self.send_message(
            run_id,
            &agent.id,
            "orchestrator",
            "result_delivery",
            &json!({"research_id": research_id, "text": outcome.text}),
        )?;
        Ok(outcome)
    }

    async fn run_brainstormer(
        &self,
        run_id: &str,
        goal: &str,
        context: &str,
        cancelled: Arc<AtomicBool>,
    ) -> Result<AgentOutcome, HarnessError> {
        let agent = self.create_agent(run_id, AgentRole::Brainstormer, None, "brainstorm")?;
        self.send_message(
            run_id,
            "planner",
            &agent.id,
            "task_assignment",
            &json!({"kind": "brainstorm", "goal": goal}),
        )?;
        let profile = self.profile_for(
            AgentRole::Brainstormer,
            self.config.repo_dir.clone(),
            self.config.timeout_for_role("brainstormer"),
            self.policy_for(AgentRole::Brainstormer),
        );
        let task = format!(
            "{BRAINSTORMER_PROMPT}\n\n## Goal\n{goal}\n\n## Shared blackboard\n{context}"
        );
        let outcome = self
            .run_agent(run_id, &agent, profile, &task, cancelled)
            .await?;
        self.send_message(
            run_id,
            &agent.id,
            "orchestrator",
            "result_delivery",
            &json!({"kind": "brainstorm", "text": outcome.text}),
        )?;
        Ok(outcome)
    }

    // -- execution ---------------------------------------------------------

    async fn phase_executing(
        self: Arc<Self>,
        run_id: &str,
        goal: &str,
        state: &mut OrchestrationState,
        cancelled: Arc<AtomicBool>,
    ) -> Result<Transition, HarnessError> {
        let Some(plan) = self.storage.latest_plan(run_id)? else {
            return Err(HarnessError::Execution(
                "executing phase reached without a plan".into(),
            ));
        };
        state.plan_version = plan.version;
        state.save(self.storage.as_ref(), run_id)?;
        let mut tasks = self.tasks_for_plan(run_id, &plan.id)?;
        if tasks.is_empty() {
            return Err(HarnessError::Execution("plan has no tasks".into()));
        }
        // A task left `running` by a crash/restart is retried, never silently
        // skipped; the rest of the plan keeps its persisted progress.
        let interrupted: Vec<PlanTask> = tasks
            .iter()
            .filter(|task| task.status == "running")
            .cloned()
            .collect();
        for task in &interrupted {
            self.storage
                .set_plan_task_status(&task.plan_id, &task.id, "pending", None)?;
            self.storage.append_event(
                run_id,
                "task.requeued",
                &json!({"task_id": task.id, "reason": "interrupted execution"}),
            )?;
        }
        if !interrupted.is_empty() {
            tasks = self.tasks_for_plan(run_id, &plan.id)?;
        }

        let mut set: JoinSet<TaskExecution> = JoinSet::new();
        loop {
            if cancelled.load(Ordering::Relaxed) {
                while set.join_next().await.is_some() {}
                return Err(HarnessError::Cancelled("run cancelled by user".into()));
            }

            while let Some(joined) = set.try_join_next() {
                let execution = joined
                    .map_err(|error| HarnessError::Internal(format!("task join: {error}")))?;
                self.complete_task(run_id, execution, &mut tasks)?;
            }
            tasks = self.propagate_blocked(run_id, &plan.id)?;

            let ready: Vec<PlanTask> = tasks
                .iter()
                .filter(|task| task.status == "pending" && dependencies_done(task, &tasks))
                .cloned()
                .collect();

            for task in ready {
                if set.len() >= self.config.max_parallel {
                    break;
                }
                if !self.try_lock_task(run_id, &task)? {
                    continue;
                }
                // Mark the task in-flight before spawning so the scheduler never
                // starts the same task twice while it is still running.
                self.storage
                    .set_plan_task_status(&task.plan_id, &task.id, "running", None)?;
                if let Some(local) = tasks.iter_mut().find(|candidate| candidate.id == task.id) {
                    local.status = "running".into();
                }
                let orch = self.clone();
                let run_id_owned = run_id.to_string();
                let goal_owned = goal.to_string();
                let cancelled_owned = cancelled.clone();
                let context = self.dependency_context(&tasks);
                self.storage.append_event(
                    run_id,
                    "task.started",
                    &json!({"task_id": task.id, "role": task.assigned_role}),
                )?;
                set.spawn(async move {
                    orch.execute_task(run_id_owned, goal_owned, task, context, cancelled_owned)
                        .await
                });
            }

            if set.is_empty() {
                if tasks.iter().any(|task| task.status == "pending") {
                    tasks = self.propagate_blocked(run_id, &plan.id)?;
                    if tasks.iter().any(|task| task.status == "pending") {
                        // Every remaining task is blocked by a failed dependency.
                        break;
                    }
                }
                break;
            }

            match tokio::time::timeout(Duration::from_millis(250), set.join_next()).await {
                Ok(Some(joined)) => {
                    let execution = joined
                        .map_err(|error| HarnessError::Internal(format!("task join: {error}")))?;
                    self.complete_task(run_id, execution, &mut tasks)?;
                }
                Ok(None) => break,
                Err(_) => {}
            }
        }

        let failed = tasks
            .iter()
            .filter(|task| matches!(task.status.as_str(), "failed" | "conflicted" | "blocked"))
            .count();
        self.storage.append_event(
            run_id,
            "execution.summary",
            &json!({
                "total": tasks.len(),
                "done": tasks.iter().filter(|task| task.status == "done").count(),
                "failed_or_blocked": failed,
            }),
        )?;
        Ok(Transition::Advance)
    }

    async fn execute_task(
        self: Arc<Self>,
        run_id: String,
        goal: String,
        task: PlanTask,
        dependency_context: String,
        cancelled: Arc<AtomicBool>,
    ) -> TaskExecution {
        let mut worktree = None;
        let repo_dir = if task.isolation == "worktree" {
            match self.worktrees.create(&run_id, &task.id) {
                Ok(created) => {
                    let path = created.path.clone();
                    worktree = Some(created);
                    path
                }
                Err(error) => {
                    return TaskExecution {
                        task_id: task.id,
                        outcome: Err(error),
                        worktree: None,
                    }
                }
            }
        } else {
            self.config.repo_dir.clone()
        };

        let agent = match self.create_agent(&run_id, AgentRole::Executor, Some(&task.id), &task.id)
        {
            Ok(agent) => agent,
            Err(error) => {
                return TaskExecution {
                    task_id: task.id,
                    outcome: Err(error),
                    worktree,
                }
            }
        };
        self.send_message(
            &run_id,
            "orchestrator",
            &agent.id,
            "task_assignment",
            &json!({"task_id": task.id, "goal": goal}),
        )
        .ok();

        let context = Blackboard::new(self.storage.as_ref(), &run_id)
            .context()
            .unwrap_or_default();
        let profile = self.profile_for(
            AgentRole::Executor,
            repo_dir,
            self.config.timeout_for_role("executor"),
            self.policy_for(AgentRole::Executor),
        );
        let task_prompt = executor_prompt(&task, &dependency_context, &context);
        let outcome = self
            .run_agent(&run_id, &agent, profile, &task_prompt, cancelled)
            .await;

        if let (Ok(_), Some(worktree_ref)) = (&outcome, worktree.as_ref()) {
            if let Err(error) = self.commit_worktree(worktree_ref, &task.id) {
                return TaskExecution {
                    task_id: task.id,
                    outcome: Err(error),
                    worktree,
                };
            }
        }

        TaskExecution {
            task_id: task.id,
            outcome,
            worktree,
        }
    }

    fn commit_worktree(&self, worktree: &Worktree, task_id: &str) -> Result<(), HarnessError> {
        let engine = GitEngine::new(
            worktree.path.clone(),
            self.config.data_dir.join("checkpoints").join("worktree"),
            GitPolicy {
                allow_write: true,
                allow_destructive: false,
            },
        );
        if !engine.is_dirty()? {
            // A task that made no changes is a valid outcome; there is nothing
            // to commit and the branch is simply merged back as-is.
            return Ok(());
        }
        engine.execute(GitOp::Add {
            paths: vec![".".into()],
        })?;
        let commit = engine.execute(GitOp::Commit {
            message: format!("aya: {task_id}"),
        })?;
        if !commit.is_success() {
            return Err(HarnessError::Execution(format!(
                "worktree commit failed: {}",
                commit.stderr.trim()
            )));
        }
        Ok(())
    }

    fn complete_task(
        &self,
        run_id: &str,
        execution: TaskExecution,
        tasks: &mut [PlanTask],
    ) -> Result<(), HarnessError> {
        let Some(task) = tasks.iter_mut().find(|task| task.id == execution.task_id) else {
            return Ok(());
        };
        let _ = self.storage.release_locks(run_id, &task.id);

        match execution.outcome {
            Ok(outcome) => {
                if let Some(worktree) = &execution.worktree {
                    match self.worktrees.integrate(worktree) {
                        Ok(integration) if integration.merged => {
                            task.status = "done".into();
                            self.storage
                                .set_plan_task_status(&task.plan_id, &task.id, "done", Some(&outcome.agent_id))?;
                            self.storage
                                .set_plan_task_result(&task.plan_id, &task.id, Some(&outcome.text), None)?;
                            self.record_task_result(run_id, task, &outcome, Some(&integration))?;
                            self.storage.append_event(
                                run_id,
                                "task.done",
                                &json!({
                                    "task_id": task.id,
                                    "agent_id": outcome.agent_id,
                                    "commit": integration.commit,
                                }),
                            )?;
                        }
                        Ok(integration) => {
                            let problem = format!(
                                "worktree merge conflict in {:?}: {}",
                                integration.conflict_files,
                                integration.conflict.clone().unwrap_or_default()
                            );
                            task.status = "conflicted".into();
                            self.storage.set_plan_task_status(
                                &task.plan_id,
                                &task.id,
                                "conflicted",
                                Some(&outcome.agent_id),
                            )?;
                            self.storage
                                .set_plan_task_result(&task.plan_id, &task.id, Some(&outcome.text), Some(&problem))?;
                            Blackboard::new(self.storage.as_ref(), run_id).write(
                                "risk",
                                &outcome.agent_id,
                                format!("conflict: {}", task.id),
                                problem.clone(),
                                integration.conflict_files.clone(),
                                "high",
                                None,
                            )?;
                            self.storage.append_event(
                                run_id,
                                "task.conflict",
                                &json!({"task_id": task.id, "conflict_files": integration.conflict_files}),
                            )?;
                        }
                        Err(error) => {
                            task.status = "failed".into();
                            let problem = format!("worktree integration failed: {error}");
                            self.storage
                                .set_plan_task_status(
                            &task.plan_id,
                            &task.id,
                            "failed",
                            Some(&outcome.agent_id),
                        )?;
                            self.storage
                                .set_plan_task_result(&task.plan_id, &task.id, Some(&outcome.text), Some(&problem))?;
                            self.storage.append_event(
                                run_id,
                                "task.failed",
                                &json!({"task_id": task.id, "error": problem}),
                            )?;
                        }
                    }
                    let _ = self.worktrees.remove(worktree);
                } else {
                    task.status = "done".into();
                    self.storage
                        .set_plan_task_status(&task.plan_id, &task.id, "done", Some(&outcome.agent_id))?;
                    self.storage
                        .set_plan_task_result(&task.plan_id, &task.id, Some(&outcome.text), None)?;
                    self.record_task_result(run_id, task, &outcome, None)?;
                    self.storage.append_event(
                        run_id,
                        "task.done",
                        &json!({"task_id": task.id, "agent_id": outcome.agent_id}),
                    )?;
                }
                self.send_message(
                    run_id,
                    &outcome.agent_id,
                    "auditor",
                    "result_delivery",
                    &json!({"task_id": task.id, "text": outcome.text}),
                )?;
            }
            Err(error) => {
                task.status = "failed".into();
                let problem = error.to_string();
                self.storage
                    .set_plan_task_status(&task.plan_id, &task.id, "failed", None)?;
                self.storage
                    .set_plan_task_result(&task.plan_id, &task.id, None, Some(&problem))?;
                self.storage.append_event(
                    run_id,
                    "task.failed",
                    &json!({"task_id": task.id, "error": problem}),
                )?;
            }
        }
        task.updated_at = now_millis();
        Ok(())
    }

    fn record_task_result(
        &self,
        run_id: &str,
        task: &PlanTask,
        outcome: &AgentOutcome,
        integration: Option<&crate::worktree::IntegrationOutcome>,
    ) -> Result<(), HarnessError> {
        let mut body = format!("{}\n\nsteps: {}", outcome.text, outcome.steps);
        if let Some(integration) = integration {
            body.push_str(&format!("\ncommit: {}", integration.commit.clone().unwrap_or_default()));
        }
        Blackboard::new(self.storage.as_ref(), run_id).write(
            "task_result",
            &outcome.agent_id,
            &task.id,
            body,
            string_array(&task.expected_files),
            "high",
            None,
        )?;
        Ok(())
    }

    fn try_lock_task(&self, run_id: &str, task: &PlanTask) -> Result<bool, HarnessError> {
        let files = task.expected_files.as_array().cloned().unwrap_or_default();
        for file in files {
            let Some(path) = file.as_str() else {
                continue;
            };
            if let Err(error) = self.storage.acquire_lock(run_id, &task.id, path) {
                let _ = self.storage.release_locks(run_id, &task.id);
                tracing::debug!("task {} skipped, resource {} locked: {}", task.id, path, error);
                return Ok(false);
            }
        }
        Ok(true)
    }

    /// Mark every task whose dependencies are not satisfiable as `blocked`.
    /// Re-reads the plan each pass so the persisted state stays authoritative.
    fn propagate_blocked(
        &self,
        run_id: &str,
        plan_id: &str,
    ) -> Result<Vec<PlanTask>, HarnessError> {
        loop {
            let tasks = self.tasks_for_plan(run_id, plan_id)?;
            let blocked: HashSet<String> = tasks
                .iter()
                .filter(|task| matches!(task.status.as_str(), "failed" | "conflicted" | "blocked"))
                .map(|task| task.id.clone())
                .collect();
            let mut changed = false;
            for task in &tasks {
                if task.status != "pending" {
                    continue;
                }
                let depends_on_failed = task
                    .dependencies
                    .as_array()
                    .cloned()
                    .unwrap_or_default()
                    .iter()
                    .filter_map(|value| value.as_str())
                    .any(|dependency| blocked.contains(dependency));
                if depends_on_failed {
                    self.storage
                        .set_plan_task_status(&task.plan_id, &task.id, "blocked", None)?;
                    changed = true;
                }
            }
            if !changed {
                return self.tasks_for_plan(run_id, plan_id);
            }
        }
    }

    fn dependency_context(&self, tasks: &[PlanTask]) -> String {
        let mut out = String::from("# Dependency results\n");
        let relevant: Vec<&PlanTask> = tasks
            .iter()
            .filter(|task| task.status == "done" || task.status == "conflicted")
            .collect();
        if relevant.is_empty() {
            out.push_str("(none completed yet)\n");
            return out;
        }
        for task in relevant {
            let result = task
                .result
                .clone()
                .unwrap_or_default()
                .split('\n')
                .take(12)
                .collect::<Vec<_>>()
                .join("\n");
            out.push_str(&format!(
                "- {} [{}]: {}\n",
                task.id,
                task.status,
                truncate(&result, 900)
            ));
        }
        out
    }

    // -- audit -------------------------------------------------------------

    async fn phase_auditing(
        self: Arc<Self>,
        run_id: &str,
        goal: &str,
        state: &mut OrchestrationState,
        cancelled: Arc<AtomicBool>,
    ) -> Result<Transition, HarnessError> {
        let Some(plan) = self.storage.latest_plan(run_id)? else {
            return Err(HarnessError::Execution("audit reached without a plan".into()));
        };
        if let Some(existing) = self
            .storage
            .list_audit(run_id)?
            .into_iter()
            .rev()
            .find(|report| {
                report.payload["plan_version"] == json!(plan.version)
                    && report.payload["cycle"] == json!(state.cycle)
            })
        {
            self.storage.append_event(
                run_id,
                "audit.reused",
                &json!({"id": existing.id, "plan_version": plan.version, "cycle": state.cycle}),
            )?;
            return Ok(Transition::Advance);
        }

        let agent = self.create_agent(run_id, AgentRole::Auditor, None, "audit")?;
        self.send_message(
            run_id,
            "orchestrator",
            &agent.id,
            "task_assignment",
            &json!({"kind": "audit", "plan_version": plan.version}),
        )?;
        let tasks = self.tasks_for_plan(run_id, &plan.id)?;
        let objective = self.objective_evidence(&tasks)?;
        let context = Blackboard::new(self.storage.as_ref(), run_id).context()?;
        let profile = self.profile_for(
            AgentRole::Auditor,
            self.config.repo_dir.clone(),
            self.config.timeout_for_role("auditor"),
            self.policy_for(AgentRole::Auditor),
        );
        let task = format!(
            "{AUDITOR_PROMPT}\n\n## Goal\n{goal}\n\n## Plan v{version}\n{tasks_json}\n\n\
             ## Objective evidence\n{objective}\n\n## Shared blackboard\n{context}\n\n\
             Return exactly one JSON object.",
            version = plan.version,
            tasks_json = serde_json::to_string_pretty(&self.tasks_json(&tasks)).unwrap_or_default(),
        );
        let outcome = self
            .run_agent(run_id, &agent, profile, &task, cancelled)
            .await?;

        let mut payload = match extract_json(&outcome.text) {
            Some(value) => serde_json::from_value::<AuditPayload>(value)
                .unwrap_or_else(|error| AuditPayload::unparseable(&error.to_string())),
            None => AuditPayload::unparseable("no JSON object in auditor reply"),
        };
        // Objective checks are merged, never replaced by the model's opinion.
        let objective_score = objective["adherence_score"].as_f64().unwrap_or(0.0);
        let model_score = payload.score.max(0) as f64;
        let combined = (model_score * 0.5 + objective_score * 100.0 * 0.5).round();
        payload.model_score = Some(model_score as i64);
        payload.score = combined.clamp(0.0, 100.0) as i64;
        payload.plan_adherence = if payload.plan_adherence > 0.0 {
            payload.plan_adherence
        } else {
            objective_score
        };
        payload.objective = objective.clone();

        let report = AuditReport {
            id: 0,
            run_id: run_id.to_string(),
            agent_id: Some(agent.id.clone()),
            payload: {
                let mut value = payload.to_value();
                value["plan_version"] = json!(plan.version);
                value["cycle"] = json!(state.cycle);
                value
            },
            created_at: now_millis(),
        };
        self.storage.append_audit(&report)?;
        self.storage.append_event(
            run_id,
            "audit.done",
            &json!({
                "agent_id": agent.id,
                "score": report.payload["score"],
                "bad": report.payload["bad"],
                "plan_version": plan.version,
                "cycle": state.cycle,
            }),
        )?;
        Ok(Transition::Advance)
    }

    fn objective_evidence(&self, tasks: &[PlanTask]) -> Result<Value, HarnessError> {
        let engine = GitEngine::new(
            self.config.repo_dir.clone(),
            self.config.data_dir.join("checkpoints").join("audit"),
            GitPolicy {
                allow_write: false,
                allow_destructive: false,
            },
        );
        let changed_files = if engine.is_dirty().unwrap_or(false) {
            let status = engine.execute(GitOp::Status)?;
            status
                .stdout
                .lines()
                .filter_map(changed_path)
                .collect::<Vec<String>>()
        } else {
            Vec::new()
        };

        let expected: HashSet<String> = tasks
            .iter()
            .flat_map(|task| task.expected_files.as_array().cloned().unwrap_or_default())
            .filter_map(|value| value.as_str().map(str::to_string))
            .collect();
        let missing: Vec<String> = expected
            .iter()
            .filter(|path| !self.config.repo_dir.join(path).exists())
            .cloned()
            .collect();
        let unexpected: Vec<String> = changed_files
            .iter()
            .filter(|path| !expected.contains(*path))
            .filter(|path| !is_ignored_change(path))
            .cloned()
            .collect();

        let total = tasks.len().max(1) as f64;
        let done = tasks.iter().filter(|task| task.status == "done").count() as f64;
        let adherence = (done / total).clamp(0.0, 1.0);
        let file_score = if expected.is_empty() {
            1.0
        } else {
            let covered = expected.len() - missing.len();
            (covered as f64 / expected.len() as f64).clamp(0.0, 1.0)
        };
        let adherence_score = (adherence * 0.6 + file_score * 0.4).clamp(0.0, 1.0);

        Ok(json!({
            "changed_files": changed_files,
            "expected_files": expected.iter().cloned().collect::<Vec<_>>(),
            "missing_files": missing,
            "unexpected_files": unexpected,
            "tasks_done": done as usize,
            "tasks_total": tasks.len(),
            "adherence_score": adherence_score,
        }))
    }

    // -- critic ------------------------------------------------------------

    async fn phase_reviewing(
        self: Arc<Self>,
        run_id: &str,
        goal: &str,
        state: &mut OrchestrationState,
        cancelled: Arc<AtomicBool>,
    ) -> Result<Transition, HarnessError> {
        let Some(plan) = self.storage.latest_plan(run_id)? else {
            return Err(HarnessError::Execution("review reached without a plan".into()));
        };
        let audits = self.storage.list_audit(run_id)?;
        let latest_audit = match audits.last() {
            Some(audit) => audit,
            None => {
                return Err(HarnessError::Execution(
                    "critic reached without an audit report".into(),
                ))
            }
        };
        if let Some(existing) = self.storage.list_critic(run_id)?.into_iter().rev().find(|review| {
            review.payload["plan_version"] == json!(plan.version)
                && review.payload["cycle"] == json!(state.cycle)
        }) {
            self.storage.append_event(
                run_id,
                "critic.reused",
                &json!({"id": existing.id, "decision": existing.decision}),
            )?;
            return Ok(self.review_transition(&existing.decision, state));
        }

        let agent = self.create_agent(run_id, AgentRole::Critic, None, "review")?;
        self.send_message(
            run_id,
            &latest_audit.agent_id.clone().unwrap_or_else(|| "auditor".into()),
            &agent.id,
            "result_delivery",
            &json!({"kind": "audit", "payload": latest_audit.payload}),
        )?;
        let tasks = self.tasks_for_plan(run_id, &plan.id)?;
        let profile = self.profile_for(
            AgentRole::Critic,
            self.config.repo_dir.clone(),
            self.config.timeout_for_role("critic"),
            self.policy_for(AgentRole::Critic),
        );
        let task = format!(
            "{CRITIC_PROMPT}\n\n## Goal\n{goal}\n\n## Audit report\n{audit}\n\n\
             ## Task status\n{tasks}\n\nReturn exactly one JSON object.",
            audit = serde_json::to_string_pretty(&latest_audit.payload).unwrap_or_default(),
            tasks = serde_json::to_string_pretty(&self.tasks_json(&tasks)).unwrap_or_default(),
        );
        let outcome = self
            .run_agent(run_id, &agent, profile, &task, cancelled)
            .await?;
        let payload = match extract_json(&outcome.text) {
            Some(value) => serde_json::from_value::<CriticPayload>(value).unwrap_or(CriticPayload {
                decision: "rework".into(),
                reasons: vec!["critic reply was not valid JSON; treating as rework".into()],
                issues: vec![],
            }),
            None => CriticPayload {
                decision: "rework".into(),
                reasons: vec!["critic reply contained no JSON object".into()],
                issues: vec![],
            },
        };
        let decision = normalize_decision(&payload.decision);
        let review = CriticReview {
            id: 0,
            run_id: run_id.to_string(),
            agent_id: Some(agent.id.clone()),
            cycle: state.cycle as i64,
            payload: {
                let mut value = json!({
                    "decision": decision,
                    "reasons": payload.reasons,
                    "issues": payload.issues,
                    "raw_decision": payload.decision,
                });
                value["plan_version"] = json!(plan.version);
                value["cycle"] = json!(state.cycle);
                value
            },
            decision: decision.clone(),
            created_at: now_millis(),
        };
        self.storage.append_critic(&review)?;
        self.storage.append_event(
            run_id,
            "critic.done",
            &json!({"agent_id": agent.id, "decision": decision, "cycle": state.cycle}),
        )?;
        Ok(self.review_transition(&decision, state))
    }

    fn review_transition(&self, decision: &str, state: &OrchestrationState) -> Transition {
        match decision {
            "approve" => Transition::Advance,
            "rework" if state.cycle < self.config.max_review_cycles => Transition::Rework {
                cycle: state.cycle + 1,
            },
            _ => Transition::Advance,
        }
    }

    fn create_rework_plan(
        &self,
        run_id: &str,
        goal: &str,
        cycle: u32,
    ) -> Result<i64, HarnessError> {
        let current = self
            .storage
            .latest_plan(run_id)?
            .ok_or_else(|| HarnessError::Execution("rework without a plan".into()))?;
        let tasks = self.tasks_for_plan(run_id, &current.id)?;
        let mut specs = Vec::new();
        for task in tasks {
            let needs_rework = matches!(
                task.status.as_str(),
                "failed" | "conflicted" | "blocked" | "pending"
            );
            let status = if needs_rework {
                "pending".to_string()
            } else {
                "done".to_string()
            };
            let description = if needs_rework {
                format!("[rework cycle {cycle}] {}", task.description)
            } else {
                task.description.clone()
            };
            specs.push(PlanTaskSpec {
                task_id: task.id,
                description,
                assigned_role: AgentRole::parse(&task.assigned_role)
                    .ok_or_else(|| HarnessError::Internal("stored role is invalid".into()))?,
                dependencies: task.dependencies.as_array().cloned().unwrap_or_default()
                    .iter()
                    .filter_map(|value| value.as_str().map(str::to_string))
                    .collect(),
                required_tools: task.required_tools.as_array().cloned().unwrap_or_default()
                    .iter()
                    .filter_map(|value| value.as_str().map(str::to_string))
                    .collect(),
                expected_files: task.expected_files.as_array().cloned().unwrap_or_default()
                    .iter()
                    .filter_map(|value| value.as_str().map(str::to_string))
                    .collect(),
                acceptance_criteria: task.acceptance_criteria.as_array().cloned().unwrap_or_default()
                    .iter()
                    .filter_map(|value| value.as_str().map(str::to_string))
                    .collect(),
                risk_level: match task.risk_level.as_str() {
                    "high" => RiskLevel::High,
                    "medium" => RiskLevel::Medium,
                    _ => RiskLevel::Low,
                },
                isolation: match task.isolation.as_str() {
                    "worktree" => Isolation::Worktree,
                    _ => Isolation::Shared,
                },
                status,
            });
        }
        let spec = PlanSpec {
            goal: goal.to_string(),
            research: research_specs(&current.payload),
            tasks: specs,
        };
        let next_version = current.version + 1;
        let plan = self.persist_plan(run_id, goal, &spec, next_version)?;
        self.storage
            .set_plan_status(&current.id, "superseded")?;
        self.storage.set_plan_status(&plan.id, "active")?;
        Ok(plan.version)
    }

    // -- aggregation -------------------------------------------------------

    async fn phase_aggregating(
        self: Arc<Self>,
        run_id: &str,
        goal: &str,
        state: &mut OrchestrationState,
    ) -> Result<Transition, HarnessError> {
        let plan = self.storage.latest_plan(run_id)?;
        let tasks = match &plan {
            Some(plan) => self.tasks_for_plan(run_id, &plan.id)?,
            None => Vec::new(),
        };
        let audits = self.storage.list_audit(run_id)?;
        let critics = self.storage.list_critic(run_id)?;
        let agents = self.storage.list_agents(run_id)?;
        let blackboard = Blackboard::new(self.storage.as_ref(), run_id);
        let conflicts = blackboard.detect_conflicts()?;
        let usage = self.usage_summary(run_id)?;
        let latest_critic = critics.last();
        let decision = latest_critic
            .map(|review| review.decision.clone())
            .unwrap_or_else(|| "rework".to_string());
        let approved = decision == "approve";
        let open_failures = tasks
            .iter()
            .any(|task| matches!(task.status.as_str(), "failed" | "conflicted" | "blocked"));

        let plans = self.storage.list_plans(run_id)?;
        let result = json!({
            "goal": goal,
            "plan_versions": plans.iter().map(|plan| json!({
                "version": plan.version,
                "status": plan.status,
                "tasks": plan.payload["tasks"].as_array().map(|tasks| tasks.len()).unwrap_or(0),
            })).collect::<Vec<_>>(),
            "tasks": self.tasks_json(&tasks),
            "agents": agents.iter().map(|agent| json!({
                "id": agent.id,
                "role": agent.role,
                "status": agent.status,
                "model": agent.model,
                "task_id": agent.task_id,
                "result": agent.result,
            })).collect::<Vec<_>>(),
            "audit": audits.last().map(|report| report.payload.clone()),
            "critic": latest_critic.map(|review| review.payload.clone()),
            "blackboard": {
                "entries": blackboard.len()?,
                "conflicts": conflicts,
            },
            "usage": usage,
            "cycles": state.cycle,
            "decision": decision,
        });
        self.storage.set_run_result(run_id, &result)?;
        let status = if approved && !open_failures {
            "done"
        } else {
            "broken"
        };
        self.storage.set_run_status(run_id, status)?;
        self.storage.append_event(
            run_id,
            if status == "done" { "run.done" } else { "run.broken" },
            &json!({
                "decision": decision,
                "open_failures": open_failures,
                "cycles": state.cycle,
                "tasks_total": tasks.len(),
            }),
        )?;
        let _ = self.storage.release_run_locks(run_id);
        self.worktrees.remove_run(run_id);
        state.phase = Phase::Completed.as_str().to_string();
        state.updated_at = now_millis();
        state.save(self.storage.as_ref(), run_id)?;
        Ok(Transition::Advance)
    }

    // -- shared helpers ----------------------------------------------------

    fn find_agent(
        &self,
        run_id: &str,
        role: AgentRole,
        task_id: Option<&str>,
    ) -> Result<Option<AgentRecord>, HarnessError> {
        for agent in self.storage.list_agents(run_id)? {
            if agent.role != role.as_str() {
                continue;
            }
            if let Some(task_id) = task_id {
                if agent.task_id.as_deref() == Some(task_id) {
                    return Ok(Some(agent));
                }
            } else if agent.task_id.is_none() && agent.status != "failed" {
                return Ok(Some(agent));
            }
        }
        Ok(None)
    }

    fn create_agent(
        &self,
        run_id: &str,
        role: AgentRole,
        task_id: Option<&str>,
        label: &str,
    ) -> Result<AgentRecord, HarnessError> {
        let now = now_millis();
        let record = AgentRecord {
            id: format!("{}_{}", role.as_str(), Uuid::new_v4().simple()),
            run_id: run_id.to_string(),
            role: role.as_str().to_string(),
            model: self.config.model_for_role(role.as_str()),
            status: "spawned".into(),
            parent_id: Some("orchestrator".into()),
            task_id: task_id.map(str::to_string),
            metadata: json!({"label": label}),
            result: Value::Null,
            created_at: now,
            updated_at: now,
        };
        self.storage.create_agent(&record)?;
        self.storage.append_event(
            run_id,
            "agent.spawned",
            &json!({
                "agent_id": record.id,
                "role": record.role,
                "task_id": record.task_id,
                "model": record.model,
            }),
        )?;
        Ok(record)
    }

    async fn run_agent(
        &self,
        run_id: &str,
        agent: &AgentRecord,
        profile: AgentProfile,
        task: &str,
        cancelled: Arc<AtomicBool>,
    ) -> Result<AgentOutcome, HarnessError> {
        if agent.status == "spawned" {
            self.storage.set_agent_status(&agent.id, "running")?;
        }
        let outcome = self
            .runtime
            .run(run_id, &agent.id, &profile, task, cancelled)
            .await;
        match &outcome {
            Ok(value) => {
                self.storage.set_agent_status(&agent.id, "done")?;
                self.storage.set_agent_result(&agent.id, &value.to_result_json())?;
                self.storage.append_event(
                    run_id,
                    "agent.done",
                    &json!({
                        "agent_id": agent.id,
                        "role": agent.role,
                        "steps": value.steps,
                        "usage_total": value.usage_total,
                    }),
                )?;
            }
            Err(HarnessError::Cancelled(reason)) => {
                self.storage.set_agent_status(&agent.id, "cancelled")?;
                self.storage.append_event(
                    run_id,
                    "agent.cancelled",
                    &json!({"agent_id": agent.id, "reason": reason}),
                )?;
            }
            Err(error) => {
                self.storage.set_agent_status(&agent.id, "failed")?;
                self.storage.append_event(
                    run_id,
                    "agent.failed",
                    &json!({"agent_id": agent.id, "error": error.to_string()}),
                )?;
            }
        }
        outcome
    }

    fn send_message(
        &self,
        run_id: &str,
        from: &str,
        to: &str,
        kind: &str,
        payload: &Value,
    ) -> Result<(), HarnessError> {
        let outgoing = crate::storage::AgentMessage {
            id: 0,
            run_id: run_id.to_string(),
            agent_id: from.to_string(),
            seq: 0,
            direction: "out".into(),
            kind: kind.to_string(),
            to_agent: Some(to.to_string()),
            payload: payload.clone(),
            created_at: now_millis(),
        };
        self.storage.append_agent_message(&outgoing)?;
        let incoming = crate::storage::AgentMessage {
            id: 0,
            run_id: run_id.to_string(),
            agent_id: to.to_string(),
            seq: 0,
            direction: "in".into(),
            kind: kind.to_string(),
            to_agent: Some(from.to_string()),
            payload: payload.clone(),
            created_at: now_millis(),
        };
        self.storage.append_agent_message(&incoming)?;
        Ok(())
    }

    fn profile_for(
        &self,
        role: AgentRole,
        repo_dir: PathBuf,
        timeout_s: u64,
        policy: ToolPolicy,
    ) -> AgentProfile {
        AgentProfile {
            role,
            model: self.config.model_for_role(role.as_str()),
            temperature: role.temperature(),
            max_steps: role.step_budget(self.config.max_steps),
            timeout_s: timeout_s.max(1),
            max_tokens: None,
            policy,
            system_prompt: if self.config.skills_prompt.trim().is_empty() {
                prompt_for(role).to_string()
            } else {
                format!("{}\n\n{}", prompt_for(role), self.config.skills_prompt)
            },
            allowed_tools: Some(self.tools_for(role)),
            repo_dir,
            router_url: self.config.router_url.clone(),
            router_api_key: self.config.router_api_key.clone(),
            sandbox_url: self.config.sandbox_url.clone(),
            sandbox_token: self.config.sandbox_token.clone(),
            fallback_model: Some(self.config.models.fallback.clone()),
        }
    }

    fn policy_for(&self, role: AgentRole) -> ToolPolicy {
        match role {
            AgentRole::Executor => ToolPolicy {
                allow_write: true,
                allow_shell: true,
                allow_sandbox: true,
                allow_git_write: false,
                allow_destructive_git: false,
                allow_credentials: false,
                allow_network: self.config.allow_network,
            },
            AgentRole::Auditor => ToolPolicy {
                allow_shell: true,
                allow_sandbox: true,
                allow_network: self.config.allow_network,
                ..ToolPolicy::read_only()
            },
            AgentRole::Researcher => ToolPolicy {
                allow_sandbox: true,
                allow_network: self.config.allow_network,
                ..ToolPolicy::read_only()
            },
            _ => ToolPolicy::read_only(),
        }
    }

    fn tools_for(&self, role: AgentRole) -> Vec<String> {
        let names: &[&str] = match role {
            AgentRole::Planner => &[
                "file_read", "file_list", "file_search", "glob", "grep", "git_status",
                "git_diff", "git_log", "git_branch",
            ],
            AgentRole::Brainstormer => &["file_read", "file_list", "file_search", "glob", "grep"],
            AgentRole::Researcher => &[
                "file_read", "file_list", "file_search", "glob", "grep", "sandbox",
                "git_status", "git_diff", "git_log", "git_branch", "web_fetch", "web_search",
            ],
            AgentRole::Executor => &[
                "file_read", "file_list", "file_search", "glob", "grep", "file_write",
                "file_edit", "file_delete", "shell_exec", "sandbox", "git_status", "git_diff",
                "git_log", "git_branch", "git_add", "git_commit", "git_apply",
            ],
            AgentRole::Auditor => &[
                "file_read", "file_list", "file_search", "glob", "grep", "shell_exec",
                "sandbox", "git_status", "git_diff", "git_log", "git_branch",
            ],
            AgentRole::Critic => &[
                "file_read", "file_list", "file_search", "glob", "grep", "git_status",
                "git_diff", "git_log", "git_branch",
            ],
        };
        let available: HashSet<String> = self.registry.names().into_iter().collect();
        let mut allowed: Vec<String> = names
            .iter()
            .filter(|name| available.contains(**name))
            .map(|name| name.to_string())
            .collect();
        // Stage 7: every role may load local skills; execution/research roles
        // also get MCP tools and (policy-gated) the credential bridge.
        if available.contains("skill") {
            allowed.push("skill".into());
        }
        if matches!(
            role,
            AgentRole::Executor | AgentRole::Researcher | AgentRole::Auditor
        ) {
            for name in &available {
                if name.starts_with("mcp__") {
                    allowed.push(name.clone());
                }
            }
        }
        if matches!(role, AgentRole::Executor | AgentRole::Researcher)
            && available.contains("credentials")
        {
            allowed.push("credentials".into());
        }
        allowed.sort();
        allowed.dedup();
        allowed
    }

    fn tasks_for_plan(&self, run_id: &str, plan_id: &str) -> Result<Vec<PlanTask>, HarnessError> {
        Ok(self
            .storage
            .list_plan_tasks(run_id)?
            .into_iter()
            .filter(|task| task.plan_id == plan_id)
            .collect())
    }

    fn tasks_json(&self, tasks: &[PlanTask]) -> Vec<Value> {
        tasks
            .iter()
            .map(|task| {
                json!({
                    "task_id": task.id,
                    "description": task.description,
                    "assigned_role": task.assigned_role,
                    "dependencies": task.dependencies,
                    "required_tools": task.required_tools,
                    "expected_files": task.expected_files,
                    "acceptance_criteria": task.acceptance_criteria,
                    "risk_level": task.risk_level,
                    "status": task.status,
                    "agent_id": task.agent_id,
                    "result": task.result,
                    "error": task.error,
                    "isolation": task.isolation,
                })
            })
            .collect()
    }

    fn usage_summary(&self, run_id: &str) -> Result<Value, HarnessError> {
        let records = self.storage.list_usage(run_id)?;
        let mut prompt: i64 = 0;
        let mut completion: i64 = 0;
        let mut by_agent = Map::new();
        for record in records {
            prompt += record.prompt_tokens;
            completion += record.completion_tokens;
            let total = record.prompt_tokens + record.completion_tokens;
            let entry = by_agent
                .entry(record.agent_id.clone())
                .or_insert_with(|| json!(0));
            *entry = json!(entry.as_i64().unwrap_or(0) + total);
        }
        Ok(json!({
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total": prompt + completion,
            "by_agent": by_agent,
        }))
    }

    fn repo_summary(&self) -> String {
        let mut out = format!("path: {}\n", self.config.repo_dir.display());
        match std::fs::read_dir(&self.config.repo_dir) {
            Ok(entries) => {
                let mut names: Vec<String> = entries
                    .flatten()
                    .take(60)
                    .map(|entry| entry.file_name().to_string_lossy().to_string())
                    .collect();
                names.sort();
                out.push_str(&format!("top_level: {}\n", names.join(", ")));
            }
            Err(error) => out.push_str(&format!("top_level: unreadable ({error})\n")),
        }
        let engine = GitEngine::new(
            self.config.repo_dir.clone(),
            self.config.data_dir.join("checkpoints").join("summary"),
            GitPolicy {
                allow_write: false,
                allow_destructive: false,
            },
        );
        match engine.execute(GitOp::BranchList) {
            Ok(outcome) if outcome.is_success() => {
                out.push_str(&format!("branches:\n{}", outcome.stdout));
            }
            _ => out.push_str("branches: unavailable\n"),
        }
        out
    }
}

fn plan_task_record(run_id: &str, plan_id: &str, task: &PlanTaskSpec) -> PlanTask {
    let now = now_millis();
    PlanTask {
        id: task.task_id.clone(),
        run_id: run_id.to_string(),
        plan_id: plan_id.to_string(),
        description: task.description.clone(),
        assigned_role: task.assigned_role.as_str().to_string(),
        dependencies: json!(task.dependencies),
        required_tools: json!(task.required_tools),
        expected_files: json!(task.expected_files),
        acceptance_criteria: json!(task.acceptance_criteria),
        risk_level: task.risk_level.as_str().to_string(),
        status: task.status.clone(),
        agent_id: None,
        result: None,
        error: None,
        isolation: task.isolation.as_str().to_string(),
        created_at: now,
        updated_at: now,
    }
}

fn research_specs(payload: &Value) -> Vec<ResearchSpec> {
    payload["research"]
        .as_array()
        .map(|items| {
            items
                .iter()
                .enumerate()
                .map(|(index, item)| ResearchSpec {
                    id: item["id"]
                        .as_str()
                        .map(str::trim)
                        .filter(|id| !id.is_empty())
                        .map(str::to_string)
                        .unwrap_or_else(|| format!("r{}", index + 1)),
                    question: item["question"]
                        .as_str()
                        .map(str::trim)
                        .filter(|question| !question.is_empty())
                        .unwrap_or("inspect the repository and report constraints")
                        .to_string(),
                    assigned_role: item["assigned_role"]
                        .as_str()
                        .and_then(AgentRole::parse)
                        .unwrap_or(AgentRole::Researcher),
                })
                .collect()
        })
        .unwrap_or_default()
}

fn dependencies_done(task: &PlanTask, tasks: &[PlanTask]) -> bool {
    task.dependencies
        .as_array()
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter_map(|value| value.as_str())
        .all(|dependency| {
            tasks
                .iter()
                .find(|candidate| candidate.id == dependency)
                .map(|candidate| candidate.status == "done")
                .unwrap_or(false)
        })
}

fn normalize_decision(value: &str) -> String {
    match value.trim().to_ascii_lowercase().as_str() {
        "approve" | "approved" | "accept" | "accepted" | "pass" | "ok" => "approve".to_string(),
        _ => "rework".to_string(),
    }
}

fn changed_path(line: &str) -> Option<String> {
    let path = line.get(3..)?.trim();
    let path = path.split(" -> ").last().unwrap_or(path);
    let path = path.trim().trim_matches('"');
    if path.is_empty() {
        None
    } else {
        Some(path.to_string())
    }
}

fn is_ignored_change(path: &str) -> bool {
    let prefixes = [".git/", "data/", "node_modules/", "target/", "dist/", ".aya/"];
    prefixes.iter().any(|prefix| path.starts_with(prefix))
}

fn truncate(value: &str, limit: usize) -> String {
    if value.chars().count() <= limit {
        return value.to_string();
    }
    let mut out: String = value.chars().take(limit).collect();
    out.push('…');
    out
}

fn executor_prompt(task: &PlanTask, dependency_context: &str, blackboard: &str) -> String {
    let criteria = task
        .acceptance_criteria
        .as_array()
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter_map(|value| value.as_str())
        .map(|value| format!("- {value}"))
        .collect::<Vec<_>>()
        .join("\n");
    let tools = task
        .required_tools
        .as_array()
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter_map(|value| value.as_str())
        .collect::<Vec<_>>()
        .join(", ");
    let files = task
        .expected_files
        .as_array()
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter_map(|value| value.as_str())
        .collect::<Vec<_>>()
        .join(", ");
    format!(
        "{EXECUTOR_PROMPT}\n\n## Task\n{}\n\n## Acceptance criteria\n{criteria}\n\n\
         ## Required tools\n{tools}\n\n## Expected files\n{files}\n\n\
         ## Dependency results\n{dependency_context}\n\n## Shared blackboard\n{blackboard}\n\n\
         When finished, reply with a concise report: what changed, how it was verified, and anything blocked.",
        task.description
    )
}

fn prompt_for(role: AgentRole) -> &'static str {
    match role {
        AgentRole::Planner => PLANNER_PROMPT,
        AgentRole::Brainstormer => BRAINSTORMER_PROMPT,
        AgentRole::Researcher => RESEARCHER_PROMPT,
        AgentRole::Executor => EXECUTOR_PROMPT,
        AgentRole::Auditor => AUDITOR_PROMPT,
        AgentRole::Critic => CRITIC_PROMPT,
    }
}

const PLANNER_PROMPT: &str = "\
You are the Planner agent. Break the goal into an ordered, dependency-aware plan.\n\
Return ONE JSON object with this shape:\n\
{\"goal\": \"...\", \"research\": [{\"id\": \"r1\", \"question\": \"...\", \"assigned_role\": \"researcher\"}], \"tasks\": [\n\
 {\"task_id\": \"t1\", \"description\": \"...\", \"assigned_role\": \"executor\", \"dependencies\": [],\n\
  \"required_tools\": [\"file_read\", \"file_write\"], \"expected_files\": [\"path/to/file\"],\n\
  \"acceptance_criteria\": [\"concrete checkable condition\"], \"risk_level\": \"low\", \"isolation\": \"shared\"}\n\
]}\n\
Rules: task_id must be unique and match [A-Za-z0-9_.-]+; dependencies must reference earlier tasks; \
every task needs at least one acceptance criterion; expected_files must stay inside the repository; \
isolation is \"shared\" (file locks) or \"worktree\" (dedicated git worktree).";

const BRAINSTORMER_PROMPT: &str = "\
You are the Brainstormer agent. Independently challenge the plan: surface alternatives, \
edge cases, hidden risks and wrong assumptions. Be concrete and concise. \
Your reply is stored on the shared blackboard as findings and risks.";

const RESEARCHER_PROMPT: &str = "\
You are the Researcher agent. Answer the assigned question using the repository. \
Cite concrete files and lines as evidence. Do not modify anything. \
Your reply is stored on the shared blackboard as a finding.";

const EXECUTOR_PROMPT: &str = "\
You are the Executor agent. Perform exactly the assigned task inside the repository.\n\
Rules: inspect first; make the smallest change that satisfies the acceptance criteria; \
verify with a real command or test before claiming success; never claim success without tool output; \
if blocked, state the exact blocker and stop. You cannot approve your own work: an independent \
Auditor and Critic review the result.";

const AUDITOR_PROMPT: &str = "\
You are the Auditor agent, independent from the Executor. Verify the actual repository state \
against the plan. Run the real checks yourself. Do not trust the Executor's report.\n\
Return ONE JSON object: {\"plan_adherence\": 0.0-1.0, \"score\": 0-100, \"bad\": [\"...\"], \
\"missing_requirements\": [\"...\"], \"unexpected_changes\": [\"...\"], \"test_results\": [\"...\"], \
\"evidence\": [\"...\"], \"recommendations\": [\"...\"]}.";

const CRITIC_PROMPT: &str = "\
You are the Critic agent. Review the audit report and the task outcomes. Decide whether the work \
can be accepted or must be redone. Be specific about what is wrong and what must change.\n\
Return ONE JSON object: {\"decision\": \"approve\" or \"rework\", \"reasons\": [\"...\"], \"issues\": [\"...\"]}.";
