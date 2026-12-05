use std::collections::VecDeque;
use std::path::Path;
use std::process::Command;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;
use std::time::Duration;

use aya_harness::error::HarnessError;
use aya_harness::executor::{ExecutionConfig, Executor};
use aya_harness::git::{GitEngine, GitOp, GitPolicy};
use aya_harness::provider::{ChatRequest, ChatResponse, ModelToolCall, Provider, Usage};
use aya_harness::storage::{Run, SqliteStorage, Storage};
use aya_harness::tools::{
    default_registry, Registry, Tool, ToolContext, ToolPermission, ToolResult,
};
use serde_json::{json, Value};
use tempfile::TempDir;

fn git(repo: &Path, args: &[&str]) {
    let output = Command::new("git")
        .args(args)
        .current_dir(repo)
        .output()
        .expect("spawn git");
    assert!(
        output.status.success(),
        "git {:?} failed: {}",
        args,
        String::from_utf8_lossy(&output.stderr)
    );
}

fn init_repo() -> TempDir {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    git(&repo, &["init", "-b", "main"]);
    git(&repo, &["config", "user.email", "aya@example.com"]);
    git(&repo, &["config", "user.name", "Aya"]);
    std::fs::write(repo.join("README.md"), "first").unwrap();
    git(&repo, &["add", "README.md"]);
    git(&repo, &["commit", "-m", "initial"]);
    dir
}

fn engine(repo: &Path, dir: &TempDir, policy: GitPolicy) -> GitEngine {
    GitEngine::new(repo.to_path_buf(), dir.path().join("checkpoints"), policy)
}

#[test]
fn status_diff_and_log_are_readable() {
    let dir = init_repo();
    let repo = dir.path().join("repo");
    let engine = engine(&repo, &dir, GitPolicy::default());

    let status = engine.execute(GitOp::Status).unwrap();
    assert!(status.is_success());
    assert!(!engine.is_dirty().unwrap());

    std::fs::write(repo.join("README.md"), "second").unwrap();
    assert!(engine.is_dirty().unwrap());
    let diff = engine
        .execute(GitOp::Diff {
            staged: false,
            path: None,
        })
        .unwrap();
    assert!(diff.is_success());
    assert!(diff.stdout.contains("second"));

    let log = engine
        .execute(GitOp::Log {
            limit: 5,
            path: None,
        })
        .unwrap();
    assert!(log.stdout.contains("initial"));
}

#[test]
fn write_operations_are_denied_by_default() {
    let dir = init_repo();
    let repo = dir.path().join("repo");
    let engine = engine(&repo, &dir, GitPolicy::default());
    std::fs::write(repo.join("README.md"), "changed").unwrap();

    assert!(matches!(
        engine.execute(GitOp::Add {
            paths: vec!["README.md".into()]
        }),
        Err(HarnessError::Permission(_))
    ));
    assert!(matches!(
        engine.execute(GitOp::Commit {
            message: "x".into()
        }),
        Err(HarnessError::Permission(_))
    ));
}

#[test]
fn commit_works_with_write_policy() {
    let dir = init_repo();
    let repo = dir.path().join("repo");
    let policy = GitPolicy {
        allow_write: true,
        allow_destructive: false,
    };
    let engine = engine(&repo, &dir, policy);
    std::fs::write(repo.join("README.md"), "changed").unwrap();

    engine
        .execute(GitOp::Add {
            paths: vec!["README.md".into()],
        })
        .unwrap();
    let commit = engine
        .execute(GitOp::Commit {
            message: "second".into(),
        })
        .unwrap();
    assert!(commit.is_success());
    assert!(!engine.is_dirty().unwrap());
}

#[test]
fn checkout_on_dirty_tree_requires_confirmation() {
    let dir = init_repo();
    let repo = dir.path().join("repo");
    git(&repo, &["branch", "feature"]);
    std::fs::write(repo.join("README.md"), "dirty").unwrap();
    let policy = GitPolicy {
        allow_write: true,
        allow_destructive: false,
    };
    let engine = engine(&repo, &dir, policy);

    let refused = engine.execute(GitOp::Checkout {
        branch: "feature".into(),
        confirm: false,
    });
    assert!(matches!(refused, Err(HarnessError::Permission(_))));

    let confirmed = engine
        .execute(GitOp::Checkout {
            branch: "feature".into(),
            confirm: true,
        })
        .unwrap();
    assert!(confirmed.is_success());
    assert!(confirmed.checkpoint.is_some());
}

#[test]
fn reset_requires_confirmation_and_hard_requires_destructive() {
    let dir = init_repo();
    let repo = dir.path().join("repo");
    let policy = GitPolicy {
        allow_write: true,
        allow_destructive: false,
    };
    let engine = engine(&repo, &dir, policy);

    assert!(matches!(
        engine.execute(GitOp::Reset {
            hard: false,
            confirm: false
        }),
        Err(HarnessError::Permission(_))
    ));
    assert!(matches!(
        engine.execute(GitOp::Reset {
            hard: true,
            confirm: true
        }),
        Err(HarnessError::Permission(_))
    ));

    let soft = engine
        .execute(GitOp::Reset {
            hard: false,
            confirm: true,
        })
        .unwrap();
    assert!(soft.is_success());
    assert!(soft.checkpoint.is_some());
}

#[test]
fn apply_on_dirty_tree_creates_checkpoint() {
    let dir = init_repo();
    let repo = dir.path().join("repo");
    let policy = GitPolicy {
        allow_write: true,
        allow_destructive: false,
    };
    let engine = engine(&repo, &dir, policy);
    std::fs::write(repo.join("README.md"), "local edit").unwrap();

    let patch = "diff --git a/new.txt b/new.txt\nnew file mode 100644\n--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+hello\n";
    std::fs::write(repo.join("change.patch"), patch).unwrap();
    let outcome = engine
        .execute(GitOp::Apply {
            patch_path: "change.patch".into(),
        })
        .unwrap();
    assert!(outcome.is_success());
    assert!(outcome.checkpoint.is_some());
    assert!(repo.join("new.txt").exists());
}

#[test]
fn executor_stops_at_max_steps() {
    let dir = TempDir::new().unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap());
    let provider = Arc::new(Mock {
        responses: std::sync::Mutex::new(
            vec![
                tool_response("file_read", "README.md"),
                tool_response("file_read", "README.md"),
            ]
            .into(),
        ),
    });
    let executor = Executor::new(
        storage.clone(),
        provider,
        Arc::new(default_registry()),
        dir.path().to_path_buf(),
    );
    let mut run = Run::new("loop");
    storage.create_run(&run).unwrap();
    run.status = "created".into();
    let config = ExecutionConfig {
        max_steps: 2,
        ..Default::default()
    };
    let result =
        futures_block_on(executor.execute(&run.id, config, Arc::new(AtomicBool::new(false))));
    assert!(result.is_err());
    let stored = storage.get_run(&run.id).unwrap().unwrap();
    assert_eq!(stored.status, "broken");
}

#[test]
fn executor_enforces_token_budget() {
    let dir = TempDir::new().unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap());
    let provider = Arc::new(Mock {
        responses: std::sync::Mutex::new(
            vec![ChatResponse {
                content: "text".into(),
                tool_calls: vec![],
                usage: Usage {
                    prompt_tokens: 8,
                    completion_tokens: 4,
                },
            }]
            .into(),
        ),
    });
    let executor = Executor::new(
        storage.clone(),
        provider,
        Arc::new(default_registry()),
        dir.path().to_path_buf(),
    );
    let run = Run::new("budget");
    storage.create_run(&run).unwrap();
    let config = ExecutionConfig {
        max_tokens: Some(5),
        ..Default::default()
    };
    let result =
        futures_block_on(executor.execute(&run.id, config, Arc::new(AtomicBool::new(false))));
    let error = result.unwrap_err().to_string();
    assert!(error.contains("token budget"), "{error}");
    assert_eq!(storage.get_run(&run.id).unwrap().unwrap().status, "broken");
}

#[test]
fn executor_retries_transient_provider_errors() {
    let dir = TempDir::new().unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap());
    let provider = Arc::new(FlakyProvider);
    let executor = Executor::new(
        storage.clone(),
        provider,
        Arc::new(default_registry()),
        dir.path().to_path_buf(),
    );
    let run = Run::new("retry");
    storage.create_run(&run).unwrap();
    let result = futures_block_on(executor.execute(
        &run.id,
        ExecutionConfig::default(),
        Arc::new(AtomicBool::new(false)),
    ));
    assert!(result.is_ok());
    let stored = storage.get_run(&run.id).unwrap().unwrap();
    assert_eq!(stored.status, "done");
    assert_eq!(stored.result["text"], "recovered");
}

#[test]
fn executor_falls_back_to_secondary_model() {
    let dir = TempDir::new().unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap());
    let mut models = std::collections::HashMap::new();
    models.insert("broken-model".to_string(), Vec::new());
    models.insert(
        "fallback-model".to_string(),
        vec![ChatResponse {
            content: "recovered".into(),
            tool_calls: vec![],
            usage: Usage {
                prompt_tokens: 1,
                completion_tokens: 1,
            },
        }],
    );
    let provider = Arc::new(aya_harness::provider::MockProvider::by_model(models));
    let executor = Executor::new(
        storage.clone(),
        provider,
        Arc::new(default_registry()),
        dir.path().to_path_buf(),
    );
    let run = Run::new("fallback");
    storage.create_run(&run).unwrap();
    let config = ExecutionConfig {
        model: "broken-model".into(),
        fallback_model: Some("fallback-model".into()),
        max_steps: 1,
        ..Default::default()
    };
    let result = futures_block_on(executor.execute(
        &run.id,
        config,
        Arc::new(AtomicBool::new(false)),
    ));
    assert!(result.is_ok(), "{result:?}");
    let stored = storage.get_run(&run.id).unwrap().unwrap();
    assert_eq!(stored.status, "done");
    assert_eq!(stored.result["text"], "recovered");
    let usage = storage.list_usage(&run.id).unwrap();
    assert_eq!(usage[0].model, "fallback-model");
}

#[test]
fn repeated_read_only_tool_calls_are_deduplicated() {
    let dir = TempDir::new().unwrap();
    std::fs::write(dir.path().join("README.md"), "hello").unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap());
    let provider = Arc::new(Mock {
        responses: std::sync::Mutex::new(
            vec![
                ChatResponse {
                    content: "reading".into(),
                    tool_calls: vec![
                        ModelToolCall {
                            id: None,
                            name: "file_read".into(),
                            arguments: json!({"path": "README.md"}),
                        },
                        ModelToolCall {
                            id: None,
                            name: "file_read".into(),
                            arguments: json!({"path": "README.md"}),
                        },
                        ModelToolCall {
                            id: None,
                            name: "file_read".into(),
                            arguments: json!({"path": "README.md"}),
                        },
                    ],
                    usage: Usage::default(),
                },
                ChatResponse {
                    content: "done".into(),
                    tool_calls: vec![],
                    usage: Usage::default(),
                },
            ]
            .into(),
        ),
    });
    let executor = Executor::new(
        storage.clone(),
        provider,
        Arc::new(default_registry()),
        dir.path().to_path_buf(),
    );
    let run = Run::new("dedup");
    storage.create_run(&run).unwrap();
    let result = futures_block_on(executor.execute(
        &run.id,
        ExecutionConfig {
            repo_dir: dir.path().to_path_buf(),
            max_steps: 3,
            ..Default::default()
        },
        Arc::new(AtomicBool::new(false)),
    ));
    assert!(result.is_ok(), "{result:?}");
    let calls = storage.list_tool_calls(&run.id).unwrap();
    assert_eq!(calls.len(), 1, "identical reads must run once: {calls:?}");
    assert_eq!(calls[0].status, "ok");
}

#[test]
fn unlimited_max_steps_zero_runs_many_steps_until_completion() {
    let dir = TempDir::new().unwrap();
    std::fs::write(dir.path().join("README.md"), "hello").unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap());
    let mut responses = Vec::new();
    for i in 0..16 {
        responses.push(ChatResponse {
            content: String::new(),
            tool_calls: vec![ModelToolCall {
                id: Some(format!("call_{i}")),
                name: "file_list".into(),
                arguments: json!({"path": "."}),
            }],
            usage: Usage::default(),
        });
    }
    responses.push(ChatResponse {
        content: "all 16 steps completed".into(),
        tool_calls: vec![],
        usage: Usage::default(),
    });
    let provider = Arc::new(Mock {
        responses: std::sync::Mutex::new(responses.into()),
    });
    let executor = Executor::new(
        storage.clone(),
        provider,
        Arc::new(default_registry()),
        dir.path().to_path_buf(),
    );
    let run = Run::new("infinite steps");
    storage.create_run(&run).unwrap();
    let result = futures_block_on(executor.execute(
        &run.id,
        ExecutionConfig {
            repo_dir: dir.path().to_path_buf(),
            max_steps: 0,
            ..Default::default()
        },
        Arc::new(AtomicBool::new(false)),
    ))
    .unwrap();
    assert_eq!(result["steps"], 17);
    assert_eq!(result["text"], "all 16 steps completed");
}

#[test]
fn malformed_tool_call_is_retried_instead_of_ending_the_agent() {
    let dir = TempDir::new().unwrap();
    std::fs::write(dir.path().join("README.md"), "hello").unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap());
    let provider = Arc::new(Mock {
        responses: std::sync::Mutex::new(
            vec![
                ChatResponse {
                    // Missing </args>: unparseable, the agent must be told to retry.
                    content: "<tool name=\"file_read\"><args>{\"path\":\"README.md\"}"
                        .into(),
                    tool_calls: vec![],
                    usage: Usage::default(),
                },
                ChatResponse {
                    content: "done".into(),
                    tool_calls: vec![],
                    usage: Usage::default(),
                },
            ]
            .into(),
        ),
    });
    let executor = Executor::new(
        storage.clone(),
        provider,
        Arc::new(default_registry()),
        dir.path().to_path_buf(),
    );
    let run = Run::new("parse retry");
    storage.create_run(&run).unwrap();
    let result = futures_block_on(executor.execute(
        &run.id,
        ExecutionConfig {
            repo_dir: dir.path().to_path_buf(),
            max_steps: 4,
            ..Default::default()
        },
        Arc::new(AtomicBool::new(false)),
    ));
    assert!(result.is_ok(), "{result:?}");
    let stored = storage.get_run(&run.id).unwrap().unwrap();
    assert_eq!(stored.status, "done");
    let calls = storage.list_tool_calls(&run.id).unwrap();
    assert!(calls.is_empty(), "malformed call must not execute: {calls:?}");
    let turns = storage.list_messages(&run.id).unwrap();
    assert!(
        turns
            .iter()
            .any(|turn| turn.content.contains("Tool call format error")),
        "the agent must be told to retry"
    );
}

#[test]
fn executor_cancellation_marks_run_cancelled() {
    let dir = TempDir::new().unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap());
    let executor = Executor::new(
        storage.clone(),
        Arc::new(HangProvider),
        Arc::new(default_registry()),
        dir.path().to_path_buf(),
    );
    let run = Run::new("cancel");
    storage.create_run(&run).unwrap();
    let cancelled = Arc::new(AtomicBool::new(false));
    let flag = cancelled.clone();
    let run_id = run.id.clone();
    let handle = std::thread::spawn(move || {
        futures_block_on(async move {
            executor
                .execute(
                    &run_id,
                    ExecutionConfig {
                        timeout_s: 30,
                        ..Default::default()
                    },
                    flag,
                )
                .await
        })
    });
    std::thread::sleep(Duration::from_millis(100));
    cancelled.store(true, std::sync::atomic::Ordering::Relaxed);
    let result = handle.join().unwrap();
    assert!(matches!(result, Err(HarnessError::Cancelled(_))));
    let stored = storage.get_run(&run.id).unwrap().unwrap();
    assert_eq!(stored.status, "cancelled");
    assert!(stored.result["error"].as_str().unwrap().contains("cancel"));
}

#[test]
fn executor_resume_reuses_persisted_history() {
    let dir = TempDir::new().unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap());
    let provider = Arc::new(RecordingProvider {
        responses: std::sync::Mutex::new(
            vec![ChatResponse {
                content: "resumed answer".into(),
                tool_calls: vec![],
                usage: Usage::default(),
            }]
            .into(),
        ),
        requests: std::sync::Mutex::new(Vec::new()),
    });
    let executor = Executor::new(
        storage.clone(),
        provider.clone(),
        Arc::new(default_registry()),
        dir.path().to_path_buf(),
    );
    let run = Run::new("resume me");
    storage.create_run(&run).unwrap();
    storage.append_message(&run.id, "system", "sys").unwrap();
    storage
        .append_message(&run.id, "user", "original task")
        .unwrap();
    storage
        .append_message(&run.id, "assistant", "<tool name=\"file_read\">")
        .unwrap();
    storage
        .append_message(&run.id, "user", "[Tool results] file body")
        .unwrap();
    storage
        .record_tool_call(
            &run.id,
            "file_read",
            &json!({"path": "a.txt"}),
            "ok",
            Some("file body"),
            None,
            Some(5),
        )
        .unwrap();
    storage
        .append_checkpoint(&run.id, &json!({"step": 1, "tool_calls": 1}))
        .unwrap();

    let result = futures_block_on(executor.execute(
        &run.id,
        ExecutionConfig {
            max_steps: 3,
            timeout_s: 30,
            ..Default::default()
        },
        Arc::new(AtomicBool::new(false)),
    ));
    let result = result.unwrap();
    assert_eq!(result["text"], "resumed answer");
    assert_eq!(result["tool_counts"].as_object().unwrap().len(), 0);

    let calls = storage.list_tool_calls(&run.id).unwrap();
    assert_eq!(
        calls.len(),
        1,
        "resume must not repeat the recorded tool call"
    );
    let sent = serde_json::to_string(&provider.requests()).unwrap();
    assert!(
        sent.contains("file body"),
        "history was not replayed: {sent}"
    );
}

#[test]
fn executor_tool_timeout_is_recorded_and_run_breaks() {
    let dir = TempDir::new().unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap());
    let provider = Arc::new(Mock {
        responses: std::sync::Mutex::new(
            vec![ChatResponse {
                content: "calling slow tool".into(),
                tool_calls: vec![ModelToolCall {
                    id: None,
                    name: "slow".into(),
                    arguments: json!({}),
                }],
                usage: Usage::default(),
            }]
            .into(),
        ),
    });
    let mut registry = Registry::new();
    registry.register(Arc::new(SlowTool));
    let executor = Executor::new(
        storage.clone(),
        provider,
        Arc::new(registry),
        dir.path().to_path_buf(),
    );
    let run = Run::new("slow tool");
    storage.create_run(&run).unwrap();

    let result = futures_block_on(executor.execute(
        &run.id,
        ExecutionConfig {
            timeout_s: 1,
            max_steps: 3,
            ..Default::default()
        },
        Arc::new(AtomicBool::new(false)),
    ));
    assert!(
        matches!(result, Err(HarnessError::Timeout(_))),
        "expected timeout, got {result:?}"
    );
    let calls = storage.list_tool_calls(&run.id).unwrap();
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0].status, "error");
    assert!(calls[0]
        .error
        .as_deref()
        .unwrap_or("")
        .contains("timed out"));
    assert_eq!(storage.get_run(&run.id).unwrap().unwrap().status, "broken");
}

struct Mock {
    responses: std::sync::Mutex<VecDeque<ChatResponse>>,
}

#[async_trait::async_trait]
impl Provider for Mock {
    async fn complete(&self, _request: ChatRequest) -> Result<ChatResponse, HarnessError> {
        let mut queue = self.responses.lock().unwrap();
        queue
            .pop_front()
            .ok_or_else(|| HarnessError::Execution("mock exhausted".into()))
    }
}

struct RecordingProvider {
    responses: std::sync::Mutex<VecDeque<ChatResponse>>,
    requests: std::sync::Mutex<Vec<ChatRequest>>,
}

impl RecordingProvider {
    fn requests(&self) -> Vec<ChatRequest> {
        self.requests.lock().unwrap().clone()
    }
}

#[async_trait::async_trait]
impl Provider for RecordingProvider {
    async fn complete(&self, request: ChatRequest) -> Result<ChatResponse, HarnessError> {
        self.requests.lock().unwrap().push(request);
        let mut queue = self.responses.lock().unwrap();
        queue
            .pop_front()
            .ok_or_else(|| HarnessError::Execution("recording mock exhausted".into()))
    }
}

struct SlowTool;

#[async_trait::async_trait]
impl Tool for SlowTool {
    fn name(&self) -> &str {
        "slow"
    }

    fn description(&self) -> &str {
        "sleeps longer than the run budget"
    }

    fn schema(&self) -> Value {
        json!({"type": "object", "properties": {}, "required": []})
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }

    async fn execute(&self, _ctx: &ToolContext, _args: &Value) -> ToolResult {
        tokio::time::sleep(Duration::from_secs(5)).await;
        ToolResult::ok("late")
    }
}

struct FlakyProvider;

#[async_trait::async_trait]
impl Provider for FlakyProvider {
    async fn complete(&self, _request: ChatRequest) -> Result<ChatResponse, HarnessError> {
        use std::sync::atomic::Ordering;
        static ATTEMPT: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let attempt = ATTEMPT.fetch_add(1, Ordering::SeqCst);
        if attempt == 0 {
            return Err(HarnessError::Execution("temporary router error".into()));
        }
        Ok(ChatResponse {
            content: "recovered".into(),
            tool_calls: vec![],
            usage: Usage::default(),
        })
    }
}

struct HangProvider;

#[async_trait::async_trait]
impl Provider for HangProvider {
    async fn complete(&self, _request: ChatRequest) -> Result<ChatResponse, HarnessError> {
        tokio::time::sleep(Duration::from_secs(30)).await;
        Ok(ChatResponse {
            content: "late".into(),
            tool_calls: vec![],
            usage: Usage::default(),
        })
    }
}

fn tool_response(name: &str, path: &str) -> ChatResponse {
    let call = ModelToolCall {
        id: None,
        name: name.into(),
        arguments: json!({"path": path}),
    };
    ChatResponse {
        content: format!("<{name}>"),
        tool_calls: vec![call],
        usage: Usage::default(),
    }
}

fn futures_block_on<F: std::future::Future>(future: F) -> F::Output {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
        .block_on(future)
}
