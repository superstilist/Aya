//! Stage 5 multi-agent orchestration tests (mock provider, no live model).
//!
//! Every test here is deterministic: the provider is scripted, the repository is
//! a throwaway git checkout, and the storage is a throwaway SQLite file. Live
//! 9Router behaviour is exercised separately and reported apart.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use async_trait::async_trait;
use serde_json::{json, Value};
use tempfile::TempDir;

use aya_harness::agent::AgentRuntime;
use aya_harness::blackboard::Blackboard;
use aya_harness::config::{HarnessConfig, ModelRoles};
use aya_harness::error::HarnessError;
use aya_harness::orchestrator::{
    extract_json, Phase, PlanSpec, PlanTaskSpec, RiskLevel,
};
use aya_harness::provider::{ChatRequest, ChatResponse, Provider, Usage};
use aya_harness::storage::{
    PlanRecord, PlanTask, Run, SqliteStorage, Storage,
};
use aya_harness::tools::default_registry;
use aya_harness::Orchestrator;

// ---------------------------------------------------------------------------
// scripted provider
// ---------------------------------------------------------------------------

type Responder = dyn Fn(&ChatRequest) -> Result<ChatResponse, HarnessError> + Send + Sync;

struct CallbackProvider {
    responder: Arc<Responder>,
    track_model: String,
    requests: Mutex<Vec<ChatRequest>>,
    current: AtomicUsize,
    max: AtomicUsize,
}

impl CallbackProvider {
    fn new(responder: Arc<Responder>, track_model: &str) -> Self {
        Self {
            responder,
            track_model: track_model.to_string(),
            requests: Mutex::new(Vec::new()),
            current: AtomicUsize::new(0),
            max: AtomicUsize::new(0),
        }
    }

    fn requests(&self) -> Vec<ChatRequest> {
        self.requests.lock().unwrap().clone()
    }

    fn max_concurrency(&self) -> usize {
        self.max.load(Ordering::SeqCst)
    }
}

#[async_trait]
impl Provider for CallbackProvider {
    async fn complete(&self, request: ChatRequest) -> Result<ChatResponse, HarnessError> {
        self.requests.lock().unwrap().push(request.clone());
        let track = request.model == self.track_model;
        if track {
            let now = self.current.fetch_add(1, Ordering::SeqCst) + 1;
            self.max.fetch_max(now, Ordering::SeqCst);
        }
        tokio::time::sleep(Duration::from_millis(15)).await;
        let result = (self.responder)(&request);
        if track {
            self.current.fetch_sub(1, Ordering::SeqCst);
        }
        result
    }
}

fn text(content: &str) -> ChatResponse {
    ChatResponse {
        content: content.to_string(),
        tool_calls: Vec::new(),
        usage: Usage::default(),
    }
}

fn last_user(request: &ChatRequest) -> String {
    request
        .messages
        .iter()
        .rev()
        .find(|message| message["role"] == "user")
        .and_then(|message| message["content"].as_str())
        .unwrap_or("")
        .to_string()
}

fn static_responder(responses: HashMap<String, String>) -> Arc<Responder> {
    Arc::new(move |request: &ChatRequest| match responses.get(&request.model) {
        Some(content) => Ok(text(content)),
        None => Err(HarnessError::Execution(format!(
            "unexpected model {}",
            request.model
        ))),
    })
}

// ---------------------------------------------------------------------------
// environment
// ---------------------------------------------------------------------------

struct TestHarness {
    _dir: TempDir,
    _repo: PathBuf,
    storage: Arc<SqliteStorage>,
    orchestrator: Arc<Orchestrator>,
    provider: Arc<CallbackProvider>,
}

fn git(repo: &Path, args: &[&str]) -> String {
    let output = Command::new("git")
        .arg("-C")
        .arg(repo)
        .args(args)
        .output()
        .expect("spawn git");
    assert!(
        output.status.success(),
        "git {args:?} failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8_lossy(&output.stdout).to_string()
}

fn setup(responder: Arc<Responder>) -> TestHarness {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    git(&repo, &["init", "-q"]);
    git(&repo, &["config", "user.email", "aya@example.com"]);
    git(&repo, &["config", "user.name", "Aya"]);
    std::fs::write(repo.join("README.md"), "# repo\n").unwrap();
    git(&repo, &["add", "."]);
    git(&repo, &["commit", "-q", "-m", "init"]);

    let data_dir = dir.path().join("data");
    let db_path = data_dir.join("harness.sqlite");
    let storage: Arc<SqliteStorage> = Arc::new(SqliteStorage::open(&db_path).unwrap());

    let config = HarnessConfig {
        host: "127.0.0.1".into(),
        port: 0,
        token: String::new(),
        router_url: "http://127.0.0.1:1/v1".into(),
        router_api_key: String::new(),
        data_dir: data_dir.clone(),
        repo_dir: repo.clone(),
        request_timeout_secs: 1,
        max_steps: 6,
        executor_timeout_s: 5,
        models: ModelRoles {
            big: "big-m".into(),
            small: "small-m".into(),
            code: "executor-m".into(),
            vision: "vision-m".into(),
            fallback: "big-m".into(),
        },
        planner_model: "planner-m".into(),
        brainstormer_model: "brainstorm-m".into(),
        researcher_model: "researcher-m".into(),
        auditor_model: "auditor-m".into(),
        critic_model: "critic-m".into(),
        max_parallel: 3,
        max_review_cycles: 2,
        planner_timeout_s: 5,
        researcher_timeout_s: 5,
        auditor_timeout_s: 5,
        critic_timeout_s: 5,
        allow_network: false,
        permissions_enabled: false,
        aya_url: "http://127.0.0.1:1".into(),
        callback_secret: String::new(),
        callback_secret_previous: String::new(),
        callback_timeout_s: 5,
        callback_max_attempts: 1,
        callback_rate_per_minute: 30,
        web_dir: std::path::PathBuf::from("missing-web"),
        sandbox_url: String::new(),
        sandbox_token: String::new(),
        skills_prompt: String::new(),
    };

    let provider = Arc::new(CallbackProvider::new(responder, "executor-m"));
    let registry = Arc::new(default_registry());
    let runtime = AgentRuntime::new(
        storage.clone(),
        provider.clone(),
        registry.clone(),
        data_dir,
    );
    let orchestrator = Arc::new(Orchestrator::new(
        storage.clone(),
        runtime,
        registry,
        Arc::new(config),
    ));

    TestHarness {
        _dir: dir,
        _repo: repo,
        storage,
        orchestrator,
        provider,
    }
}

impl TestHarness {
    fn new_run(&self, goal: &str) -> String {
        let run = Run::new(goal);
        self.storage.create_run(&run).unwrap();
        run.id
    }

    async fn drive(&self, run_id: &str) -> Value {
        let cancelled = Arc::new(AtomicBool::new(false));
        self.orchestrator
            .clone()
            .drive(run_id, cancelled)
            .await
            .unwrap()
    }
}

// ---------------------------------------------------------------------------
// plan schema
// ---------------------------------------------------------------------------

fn valid_plan_value() -> Value {
    json!({
        "goal": "demo goal",
        "research": [{"id": "r1", "question": "what exists", "assigned_role": "researcher"}],
        "tasks": [
            {
                "task_id": "t1",
                "description": "first",
                "assigned_role": "executor",
                "dependencies": [],
                "required_tools": ["file_read"],
                "expected_files": ["a.txt"],
                "acceptance_criteria": ["a.txt exists"],
                "risk_level": "low",
                "isolation": "shared"
            },
            {
                "task_id": "t2",
                "description": "second",
                "assigned_role": "executor",
                "dependencies": ["t1"],
                "required_tools": [],
                "expected_files": [],
                "acceptance_criteria": ["done"],
                "risk_level": "medium",
                "isolation": "worktree"
            }
        ]
    })
}

#[test]
fn plan_spec_accepts_a_valid_plan() {
    let spec = PlanSpec::parse(&valid_plan_value()).expect("valid plan");
    assert_eq!(spec.goal, "demo goal");
    assert_eq!(spec.research.len(), 1);
    assert_eq!(spec.tasks.len(), 2);
    assert_eq!(spec.tasks[1].dependencies, vec!["t1".to_string()]);
    assert_eq!(spec.tasks[1].risk_level, RiskLevel::Medium);
    assert_eq!(spec.tasks[0].isolation.as_str(), "shared");
    assert_eq!(spec.tasks[1].isolation.as_str(), "worktree");
}

#[test]
fn plan_spec_rejects_structural_problems() {
    let mut duplicate = valid_plan_value();
    duplicate["tasks"][1]["task_id"] = json!("t1");
    assert!(PlanSpec::parse(&duplicate).unwrap_err().contains("duplicate"));

    let mut unknown = valid_plan_value();
    unknown["tasks"][1]["dependencies"] = json!(["nope"]);
    assert!(PlanSpec::parse(&unknown).unwrap_err().contains("unknown task"));

    let mut cycle = valid_plan_value();
    cycle["tasks"][0]["dependencies"] = json!(["t2"]);
    assert!(PlanSpec::parse(&cycle).unwrap_err().contains("cycle"));

    let mut self_dep = valid_plan_value();
    self_dep["tasks"][0]["dependencies"] = json!(["t1"]);
    assert!(PlanSpec::parse(&self_dep)
        .unwrap_err()
        .contains("depends on itself"));

    let mut escape = valid_plan_value();
    escape["tasks"][0]["expected_files"] = json!(["../outside.txt"]);
    assert!(PlanSpec::parse(&escape).unwrap_err().contains("inside"));

    let mut no_criteria = valid_plan_value();
    no_criteria["tasks"][0]["acceptance_criteria"] = json!([]);
    assert!(PlanSpec::parse(&no_criteria)
        .unwrap_err()
        .contains("acceptance criterion"));

    let mut bad_role = valid_plan_value();
    bad_role["tasks"][0]["assigned_role"] = json!("wizard");
    assert!(PlanSpec::parse(&bad_role).unwrap_err().contains("role"));

    let mut bad_risk = valid_plan_value();
    bad_risk["tasks"][0]["risk_level"] = json!("extreme");
    assert!(PlanSpec::parse(&bad_risk)
        .unwrap_err()
        .contains("risk_level"));

    let mut bad_isolation = valid_plan_value();
    bad_isolation["tasks"][0]["isolation"] = json!("vault");
    assert!(PlanSpec::parse(&bad_isolation)
        .unwrap_err()
        .contains("isolation"));

    let mut empty = valid_plan_value();
    empty["tasks"] = json!([]);
    assert!(PlanSpec::parse(&empty).unwrap_err().contains("at least one"));
}

#[test]
fn phase_machine_is_explicit_and_total() {
    assert_eq!(Phase::Planning.next(), Phase::Researching);
    assert_eq!(Phase::Researching.next(), Phase::Executing);
    assert_eq!(Phase::Executing.next(), Phase::Auditing);
    assert_eq!(Phase::Auditing.next(), Phase::Reviewing);
    assert_eq!(Phase::Reviewing.next(), Phase::Aggregating);
    assert_eq!(Phase::Aggregating.next(), Phase::Completed);
    assert!(Phase::Completed.is_terminal());
    assert!(Phase::Failed.is_terminal());
    assert_eq!(Phase::parse("EXECUTING"), Some(Phase::Executing));
    assert_eq!(Phase::parse("nonsense"), None);
}

#[test]
fn extract_json_handles_fenced_and_plain_replies() {
    let fenced = "Here you go:\n```json\n{\"goal\": \"x\", \"tasks\": []}\n```";
    assert_eq!(extract_json(fenced).unwrap()["goal"], "x");
    let plain = "{\"goal\": \"y\"}";
    assert_eq!(extract_json(plain).unwrap()["goal"], "y");
    let prose = "sure, {\"goal\": \"z\"} done";
    assert_eq!(extract_json(prose).unwrap()["goal"], "z");
    assert!(extract_json("no json here").is_none());
    // A malformed tool call's <args> JSON is not the agent's answer.
    let tool_only = "<tool name=\"shell_exec\"><args {\"command\":\"ls\"}</args></tool>";
    assert!(extract_json(tool_only).is_none());
    let tool_then_answer = format!("{tool_only}\n{{\"goal\": \"after\"}}");
    assert_eq!(extract_json(&tool_then_answer).unwrap()["goal"], "after");
}

// ---------------------------------------------------------------------------
// blackboard
// ---------------------------------------------------------------------------

#[test]
fn blackboard_digest_is_attributed_and_detects_conflicts() {
    let dir = TempDir::new().unwrap();
    let storage = SqliteStorage::open(&dir.path().join("data").join("h.sqlite")).unwrap();
    let run = Run::new("blackboard");
    storage.create_run(&run).unwrap();
    let board = Blackboard::new(&storage, &run.id);

    board
        .write("file_ref", "researcher_a", "src/lib.rs", "original", vec!["src/lib.rs".into()], "high", None)
        .unwrap();
    board
        .write("file_ref", "researcher_b", "src/lib.rs", "changed", vec!["src/lib.rs".into()], "high", None)
        .unwrap();
    board
        .write("decision", "planner", "use sqlite", "sqlite chosen", vec![], "high", None)
        .unwrap();

    let context = board.context().unwrap();
    assert!(context.contains("[1]"));
    assert!(context.contains("src/lib.rs"));
    assert!(context.contains("by researcher_a"));
    assert!(!context.contains("original\nchanged")); // digest, not transcripts

    let conflicts = board.detect_conflicts().unwrap();
    assert_eq!(conflicts.len(), 1);
    assert_eq!(conflicts[0]["type"], "resource_conflict");
    assert_eq!(conflicts[0]["resource"], "src/lib.rs");
    assert_eq!(board.file_refs().unwrap(), vec!["src/lib.rs".to_string()]);
}

#[test]
fn blackboard_identical_claims_do_not_conflict() {
    let dir = TempDir::new().unwrap();
    let storage = SqliteStorage::open(&dir.path().join("data").join("h.sqlite")).unwrap();
    let run = Run::new("blackboard");
    storage.create_run(&run).unwrap();
    let board = Blackboard::new(&storage, &run.id);
    board
        .write("task_result", "executor", "t1", "same", vec![], "high", None)
        .unwrap();
    board
        .write("task_result", "auditor", "t1", "same", vec![], "high", None)
        .unwrap();
    assert!(board.detect_conflicts().unwrap().is_empty());
}

#[test]
fn concurrent_blackboard_writes_are_all_persisted_in_order() {
    let dir = TempDir::new().unwrap();
    let storage = Arc::new(
        SqliteStorage::open(&dir.path().join("data").join("h.sqlite")).unwrap(),
    );
    let run = Run::new("concurrent blackboard");
    storage.create_run(&run).unwrap();

    let mut handles = Vec::new();
    for index in 0..8u32 {
        let storage = storage.clone();
        let run_id = run.id.clone();
        handles.push(std::thread::spawn(move || {
            let board = Blackboard::new(storage.as_ref(), &run_id);
            board
                .write(
                    "finding",
                    &format!("agent_{index}"),
                    format!("f{index}"),
                    format!("body {index}"),
                    vec![],
                    "medium",
                    None,
                )
                .unwrap();
        }));
    }
    for handle in handles {
        handle.join().unwrap();
    }

    let board = Blackboard::new(storage.as_ref(), &run.id);
    let entries = board.list(None).unwrap();
    assert_eq!(entries.len(), 8);
    let mut seqs: Vec<i64> = entries.iter().map(|entry| entry.seq).collect();
    seqs.sort_unstable();
    assert_eq!(seqs, (1..=8).collect::<Vec<_>>());
    let sources: HashSet<String> = entries
        .iter()
        .map(|entry| entry.source_agent.clone())
        .collect();
    assert_eq!(sources.len(), 8);
}

// ---------------------------------------------------------------------------
// full orchestrated run
// ---------------------------------------------------------------------------

fn plan_json() -> String {
    valid_plan_value().to_string()
}

fn audit_json(score: i64) -> String {
    json!({
        "plan_adherence": 0.9,
        "score": score,
        "bad": [],
        "missing_requirements": [],
        "unexpected_changes": [],
        "test_results": [],
        "evidence": ["inspected the worktree"],
        "recommendations": []
    })
    .to_string()
}

fn critic_json(decision: &str) -> String {
    json!({"decision": decision, "reasons": ["looks complete"], "issues": []}).to_string()
}

fn full_responder() -> Arc<Responder> {
    static_responder(HashMap::from([
        ("planner-m".to_string(), plan_json()),
        ("brainstorm-m".to_string(), "consider edge cases".to_string()),
        ("researcher-m".to_string(), "README.md is the entry point".to_string()),
        ("executor-m".to_string(), "executor report: done".to_string()),
        ("auditor-m".to_string(), audit_json(90)),
        ("critic-m".to_string(), critic_json("approve")),
    ]))
}

#[tokio::test]
async fn orchestrated_run_completes_with_all_roles() {
    let harness = setup(full_responder());
    let run_id = harness.new_run("build demo");
    let result = harness.drive(&run_id).await;

    let run = harness.storage.get_run(&run_id).unwrap().unwrap();
    for task in harness.storage.list_plan_tasks(&run_id).unwrap() {
        eprintln!("DEBUG task {} status={} err={:?}", task.id, task.status, task.error);
    }
    for event in harness.storage.list_events(&run_id).unwrap() {
        eprintln!("DEBUG event {} {:?}", event.kind, event.payload);
    }
    assert_eq!(run.status, "done");
    assert_eq!(result["decision"], "approve");

    let plan = harness.storage.latest_plan(&run_id).unwrap().unwrap();
    assert_eq!(plan.version, 1);
    let tasks = harness.storage.list_plan_tasks(&run_id).unwrap();
    assert_eq!(tasks.len(), 2);
    assert!(tasks.iter().all(|task| task.status == "done"));

    let agents = harness.storage.list_agents(&run_id).unwrap();
    let roles: Vec<&str> = agents.iter().map(|agent| agent.role.as_str()).collect();
    for expected in ["planner", "brainstormer", "researcher", "auditor", "critic"] {
        assert!(roles.contains(&expected), "missing role {expected}: {roles:?}");
    }
    assert_eq!(roles.iter().filter(|role| **role == "executor").count(), 2);
    assert!(agents.iter().all(|agent| agent.status == "done"));

    let audits = harness.storage.list_audit(&run_id).unwrap();
    assert_eq!(audits.len(), 1);
    assert!(audits[0].payload["score"].as_i64().unwrap() > 0);
    assert_eq!(audits[0].payload["plan_version"], 1);

    let critics = harness.storage.list_critic(&run_id).unwrap();
    assert_eq!(critics.len(), 1);
    assert_eq!(critics[0].decision, "approve");

    let board = Blackboard::new(harness.storage.as_ref(), &run_id);
    assert!(board.len().unwrap() >= 4);

    let messages = harness.storage.list_agent_messages(&run_id).unwrap();
    assert!(messages.iter().any(|message| message.kind == "task_assignment"));
    assert!(messages.iter().any(|message| message.kind == "result_delivery"));
    assert!(messages
        .iter()
        .any(|message| message.direction == "out" && message.to_agent.is_some()));

    let events: Vec<String> = harness
        .storage
        .list_events(&run_id)
        .unwrap()
        .into_iter()
        .map(|event| event.kind)
        .collect();
    for expected in [
        "plan.created",
        "research.done",
        "task.started",
        "task.done",
        "audit.done",
        "critic.done",
        "run.done",
    ] {
        assert!(events.contains(&expected.to_string()), "missing event {expected}: {events:?}");
    }

    let usage = harness.storage.list_usage(&run_id).unwrap();
    assert!(!usage.is_empty());
    assert!(usage.iter().all(|record| !record.agent_id.is_empty()));
}

#[tokio::test]
async fn driving_a_finished_run_is_idempotent() {
    let harness = setup(full_responder());
    let run_id = harness.new_run("build demo");
    let first = harness.drive(&run_id).await;

    let agents_before = harness.storage.list_agents(&run_id).unwrap().len();
    let events_before = harness.storage.list_events(&run_id).unwrap().len();
    let usage_before = harness.storage.list_usage(&run_id).unwrap().len();

    let second = harness.drive(&run_id).await;
    assert_eq!(first, second);
    assert_eq!(harness.storage.list_agents(&run_id).unwrap().len(), agents_before);
    assert_eq!(harness.storage.list_events(&run_id).unwrap().len(), events_before);
    assert_eq!(harness.storage.list_usage(&run_id).unwrap().len(), usage_before);
}

#[tokio::test]
async fn resume_reuses_a_persisted_plan_without_replanning() {
    let harness = setup(full_responder());
    let run_id = harness.new_run("resume");
    let goal = "resume goal";

    let plan = PlanRecord {
        id: "plan_resume".into(),
        run_id: run_id.clone(),
        version: 1,
        goal: goal.into(),
        payload: valid_plan_value(),
        status: "active".into(),
        created_at: 0,
    };
    harness.storage.create_plan(&plan).unwrap();
    let task = PlanTask {
        id: "t1".into(),
        run_id: run_id.clone(),
        plan_id: plan.id.clone(),
        description: "already finished".into(),
        assigned_role: "executor".into(),
        dependencies: json!([]),
        required_tools: json!([]),
        expected_files: json!([]),
        acceptance_criteria: json!(["done"]),
        risk_level: "low".into(),
        status: "done".into(),
        agent_id: None,
        result: Some("done".into()),
        error: None,
        isolation: "shared".into(),
        created_at: 0,
        updated_at: 0,
    };
    harness.storage.create_plan_task(&task).unwrap();
    harness
        .storage
        .set_run_metadata(
            &run_id,
            &json!({"orchestration": {"phase": "executing", "cycle": 0, "plan_version": 1, "updated_at": 0}}),
        )
        .unwrap();

    harness.drive(&run_id).await;

    let agents = harness.storage.list_agents(&run_id).unwrap();
    assert!(!agents.iter().any(|agent| agent.role == "planner"));
    let events: Vec<String> = harness
        .storage
        .list_events(&run_id)
        .unwrap()
        .into_iter()
        .map(|event| event.kind)
        .collect();
    assert!(!events.contains(&"plan.created".to_string()));
    let run = harness.storage.get_run(&run_id).unwrap().unwrap();
    assert_eq!(run.status, "done");
}

// ---------------------------------------------------------------------------
// scheduling
// ---------------------------------------------------------------------------

fn parallel_plan(task_ids: &[&str]) -> Value {
    let tasks: Vec<Value> = task_ids
        .iter()
        .enumerate()
        .map(|(_index, task_id)| {
            json!({
                "task_id": task_id,
                "description": format!("independent {task_id}"),
                "assigned_role": "executor",
                "dependencies": [],
                "required_tools": [],
                "expected_files": [],
                "acceptance_criteria": ["done"],
                "risk_level": "low",
                "isolation": "shared"
            })
        })
        .collect();
    json!({"goal": "parallel", "research": [], "tasks": tasks})
}

fn plan_with_tasks(value: Value) -> String {
    value.to_string()
}

#[tokio::test]
async fn independent_tasks_run_in_parallel() {
    let mut responses = HashMap::new();
    responses.insert("planner-m".to_string(), plan_with_tasks(parallel_plan(&["t1", "t2", "t3"])));
    responses.insert("brainstorm-m".to_string(), "ideas".to_string());
    responses.insert("executor-m".to_string(), "done".to_string());
    responses.insert("auditor-m".to_string(), audit_json(90));
    responses.insert("critic-m".to_string(), critic_json("approve"));
    let harness = setup(static_responder(responses));

    let run_id = harness.new_run("parallel");
    harness.drive(&run_id).await;

    assert!(
        harness.provider.max_concurrency() >= 2,
        "expected real parallelism, max concurrency was {}",
        harness.provider.max_concurrency()
    );
    // Every role really asked the model: planner, brainstormer, three executors,
    // auditor and critic.
    assert!(harness.provider.requests().len() >= 7);
    let tasks = harness.storage.list_plan_tasks(&run_id).unwrap();
    assert!(tasks.iter().all(|task| task.status == "done"));

    // Duplicate-execution prevention: each task started exactly once.
    let starts: Vec<String> = harness
        .storage
        .list_events(&run_id)
        .unwrap()
        .into_iter()
        .filter(|event| event.kind == "task.started")
        .map(|event| event.payload["task_id"].as_str().unwrap_or("").to_string())
        .collect();
    assert_eq!(starts.len(), 3, "each task must start exactly once: {starts:?}");
    let unique: HashSet<String> = starts.iter().cloned().collect();
    assert_eq!(unique.len(), 3);
}

#[tokio::test]
async fn dependent_tasks_are_serialized() {
    let value = json!({
        "goal": "dependent",
        "research": [],
        "tasks": [
            {"task_id": "t1", "description": "first", "assigned_role": "executor",
             "dependencies": [], "required_tools": [], "expected_files": [],
             "acceptance_criteria": ["done"], "risk_level": "low", "isolation": "shared"},
            {"task_id": "t2", "description": "second", "assigned_role": "executor",
             "dependencies": ["t1"], "required_tools": [], "expected_files": [],
             "acceptance_criteria": ["done"], "risk_level": "low", "isolation": "shared"}
        ]
    });
    let mut responses = HashMap::new();
    responses.insert("planner-m".to_string(), value.to_string());
    responses.insert("brainstorm-m".to_string(), "ideas".to_string());
    responses.insert("executor-m".to_string(), "done".to_string());
    responses.insert("auditor-m".to_string(), audit_json(90));
    responses.insert("critic-m".to_string(), critic_json("approve"));
    let harness = setup(static_responder(responses));

    let run_id = harness.new_run("dependent");
    harness.drive(&run_id).await;

    assert_eq!(harness.provider.max_concurrency(), 1);
}

#[tokio::test]
async fn shared_file_locks_serialize_overlapping_tasks() {
    let value = json!({
        "goal": "overlap",
        "research": [],
        "tasks": [
            {"task_id": "t1", "description": "first", "assigned_role": "executor",
             "dependencies": [], "required_tools": [], "expected_files": ["shared.txt"],
             "acceptance_criteria": ["done"], "risk_level": "low", "isolation": "shared"},
            {"task_id": "t2", "description": "second", "assigned_role": "executor",
             "dependencies": [], "required_tools": [], "expected_files": ["shared.txt"],
             "acceptance_criteria": ["done"], "risk_level": "low", "isolation": "shared"}
        ]
    });
    let mut responses = HashMap::new();
    responses.insert("planner-m".to_string(), value.to_string());
    responses.insert("brainstorm-m".to_string(), "ideas".to_string());
    responses.insert("executor-m".to_string(), "done".to_string());
    responses.insert("auditor-m".to_string(), audit_json(90));
    responses.insert("critic-m".to_string(), critic_json("approve"));
    let harness = setup(static_responder(responses));

    let run_id = harness.new_run("overlap");
    harness.drive(&run_id).await;

    assert_eq!(
        harness.provider.max_concurrency(),
        1,
        "overlapping expected_files must be serialized by resource locks"
    );
    let locks = harness.storage.list_locks(&run_id).unwrap();
    assert!(locks.is_empty(), "locks must be released after completion");
}

// ---------------------------------------------------------------------------
// failure isolation / auditor / critic
// ---------------------------------------------------------------------------

#[tokio::test]
async fn failing_task_blocks_only_its_dependents() {
    let value = json!({
        "goal": "failure isolation",
        "research": [],
        "tasks": [
            {"task_id": "t1", "description": "boom task", "assigned_role": "executor",
             "dependencies": [], "required_tools": [], "expected_files": [],
             "acceptance_criteria": ["done"], "risk_level": "low", "isolation": "shared"},
            {"task_id": "t2", "description": "dependent", "assigned_role": "executor",
             "dependencies": ["t1"], "required_tools": [], "expected_files": [],
             "acceptance_criteria": ["done"], "risk_level": "low", "isolation": "shared"},
            {"task_id": "t3", "description": "independent", "assigned_role": "executor",
             "dependencies": [], "required_tools": [], "expected_files": [],
             "acceptance_criteria": ["done"], "risk_level": "low", "isolation": "shared"}
        ]
    });
    let responder: Arc<Responder> = Arc::new(move |request: &ChatRequest| {
        match request.model.as_str() {
            "planner-m" => Ok(text(&value.to_string())),
            "brainstorm-m" => Ok(text("ideas")),
            "executor-m" => {
                if last_user(request).contains("boom task") {
                    Err(HarnessError::Execution("task exploded".into()))
                } else {
                    Ok(text("done"))
                }
            }
            "auditor-m" => Ok(text(&audit_json(40))),
            "critic-m" => Ok(text(&critic_json("rework"))),
            other => Err(HarnessError::Execution(format!("unexpected model {other}"))),
        }
    });
    let harness = setup(responder);

    let run_id = harness.new_run("failure isolation");
    let result = harness.drive(&run_id).await;

    let tasks = harness.storage.list_plan_tasks(&run_id).unwrap();
    let status = |id: &str| {
        tasks
            .iter()
            .find(|task| task.id == id)
            .map(|task| task.status.clone())
            .unwrap_or_default()
    };
    assert_eq!(status("t1"), "failed");
    assert_eq!(status("t2"), "blocked");
    assert_eq!(status("t3"), "done");

    let run = harness.storage.get_run(&run_id).unwrap().unwrap();
    assert_eq!(run.status, "broken");
    assert_eq!(result["decision"], "rework");
}

#[tokio::test]
async fn auditor_objective_evidence_cannot_be_overridden() {
    let value = json!({
        "goal": "audit evidence",
        "research": [],
        "tasks": [
            {"task_id": "t1", "description": "create file", "assigned_role": "executor",
             "dependencies": [], "required_tools": [], "expected_files": ["missing.txt"],
             "acceptance_criteria": ["missing.txt exists"], "risk_level": "low", "isolation": "shared"}
        ]
    });
    let mut responses = HashMap::new();
    responses.insert("planner-m".to_string(), value.to_string());
    responses.insert("brainstorm-m".to_string(), "ideas".to_string());
    responses.insert("executor-m".to_string(), "done".to_string());
    responses.insert("auditor-m".to_string(), audit_json(100));
    responses.insert("critic-m".to_string(), critic_json("approve"));
    let harness = setup(static_responder(responses));

    let run_id = harness.new_run("audit evidence");
    harness.drive(&run_id).await;

    let audits = harness.storage.list_audit(&run_id).unwrap();
    let payload = &audits[0].payload;
    assert_eq!(payload["model_score"], 100);
    assert_eq!(payload["objective"]["missing_files"], json!(["missing.txt"]));
    assert!(payload["objective"]["adherence_score"].as_f64().unwrap() < 1.0);
    // 50% model (100) + 50% objective (0.6 * 100) = 80.
    assert_eq!(payload["score"], 80);
}

#[tokio::test]
async fn critic_rework_creates_a_new_plan_version_and_reexecutes() {
    let executor_calls = Arc::new(AtomicUsize::new(0));
    let critic_calls = Arc::new(AtomicUsize::new(0));
    let value = json!({
        "goal": "rework",
        "research": [],
        "tasks": [
            {"task_id": "t1", "description": "flaky task", "assigned_role": "executor",
             "dependencies": [], "required_tools": [], "expected_files": [],
             "acceptance_criteria": ["done"], "risk_level": "low", "isolation": "shared"}
        ]
    });
    let responder: Arc<Responder> = Arc::new(move |request: &ChatRequest| {
        match request.model.as_str() {
            "planner-m" => Ok(text(&value.to_string())),
            "brainstorm-m" => Ok(text("ideas")),
            "executor-m" => {
                let call = executor_calls.fetch_add(1, Ordering::SeqCst);
                if call == 0 {
                    Err(HarnessError::Internal("first attempt fails".into()))
                } else {
                    Ok(text("second attempt done"))
                }
            }
            "auditor-m" => Ok(text(&audit_json(70))),
            "critic-m" => {
                let call = critic_calls.fetch_add(1, Ordering::SeqCst);
                if call == 0 {
                    Ok(text(&critic_json("rework")))
                } else {
                    Ok(text(&critic_json("approve")))
                }
            }
            other => Err(HarnessError::Execution(format!("unexpected model {other}"))),
        }
    });
    let harness = setup(responder);

    let run_id = harness.new_run("rework");
    let result = harness.drive(&run_id).await;
    for plan in harness.storage.list_plans(&run_id).unwrap() {
        eprintln!("DEBUG plan v{} status={}", plan.version, plan.status);
    }
    for task in harness.storage.list_plan_tasks(&run_id).unwrap() {
        eprintln!("DEBUG task plan={} id={} status={} err={:?}", task.plan_id, task.id, task.status, task.error);
    }
    for event in harness.storage.list_events(&run_id).unwrap() {
        eprintln!("DEBUG event {} {:?}", event.kind, event.payload);
    }

    let plans = harness.storage.list_plans(&run_id).unwrap();
    assert_eq!(plans.len(), 2);
    assert_eq!(plans[0].version, 1);
    assert_eq!(plans[0].status, "superseded");
    assert_eq!(plans[1].version, 2);
    assert_eq!(plans[1].status, "active");

    let critics = harness.storage.list_critic(&run_id).unwrap();
    assert_eq!(critics.len(), 2);
    assert_eq!(critics[0].decision, "rework");
    assert_eq!(critics[1].decision, "approve");

    let executors: Vec<_> = harness
        .storage
        .list_agents(&run_id)
        .unwrap()
        .into_iter()
        .filter(|agent| agent.role == "executor")
        .collect();
    assert_eq!(executors.len(), 2, "rework must re-execute the failed task");

    let events: Vec<String> = harness
        .storage
        .list_events(&run_id)
        .unwrap()
        .into_iter()
        .map(|event| event.kind)
        .collect();
    assert!(events.contains(&"plan.updated".to_string()));

    let run = harness.storage.get_run(&run_id).unwrap().unwrap();
    assert_eq!(run.status, "done");
    assert_eq!(result["cycles"], 1);
}

#[tokio::test]
async fn cancellation_marks_the_run_cancelled() {
    let responder: Arc<Responder> = Arc::new(|request: &ChatRequest| {
        match request.model.as_str() {
            "planner-m" => {
                // Slow enough for the test to cancel while planning.
                std::thread::sleep(Duration::from_millis(300));
                Ok(text(&plan_json()))
            }
            _ => Ok(text("done")),
        }
    });
    let harness = setup(responder);
    let run_id = harness.new_run("cancel");
    let cancelled = Arc::new(AtomicBool::new(false));
    let orch = harness.orchestrator.clone();
    let task_run_id = run_id.clone();
    let task_cancelled = cancelled.clone();
    let handle = tokio::spawn(async move { orch.drive(&task_run_id, task_cancelled).await });
    tokio::time::sleep(Duration::from_millis(40)).await;
    cancelled.store(true, Ordering::SeqCst);
    let outcome = handle.await.unwrap();

    assert!(outcome.is_err());
    let run = harness.storage.get_run(&run_id).unwrap().unwrap();
    assert_eq!(run.status, "cancelled");
    let events: Vec<String> = harness
        .storage
        .list_events(&run_id)
        .unwrap()
        .into_iter()
        .map(|event| event.kind)
        .collect();
    assert!(events.contains(&"run.cancelled".to_string()));
}

// ---------------------------------------------------------------------------
// role routing
// ---------------------------------------------------------------------------

#[tokio::test]
async fn role_model_routing_is_per_role() {
    let harness = setup(full_responder());
    let run_id = harness.new_run("routing");
    harness.drive(&run_id).await;

    let agents = harness.storage.list_agents(&run_id).unwrap();
    let model_for = |role: &str| {
        agents
            .iter()
            .find(|agent| agent.role == role)
            .map(|agent| agent.model.clone())
            .unwrap_or_default()
    };
    assert_eq!(model_for("planner"), "planner-m");
    assert_eq!(model_for("brainstormer"), "brainstorm-m");
    assert_eq!(model_for("researcher"), "researcher-m");
    assert_eq!(model_for("executor"), "executor-m");
    assert_eq!(model_for("auditor"), "auditor-m");
    assert_eq!(model_for("critic"), "critic-m");
}

#[tokio::test]
async fn plan_task_spec_fields_are_persisted() {
    let spec = PlanSpec::parse(&valid_plan_value()).unwrap();
    let task: &PlanTaskSpec = &spec.tasks[0];
    assert_eq!(task.task_id, "t1");
    assert_eq!(task.assigned_role.as_str(), "executor");
    assert_eq!(task.risk_level, RiskLevel::Low);
    assert_eq!(task.status, "pending");
}
