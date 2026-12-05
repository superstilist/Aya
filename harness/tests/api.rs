use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use axum::body::Body;
use axum::http::{Request, StatusCode};
use http_body_util::BodyExt;
use serde_json::{json, Value};
use tempfile::TempDir;
use tower::ServiceExt;

use aya_harness::agent::AgentRuntime;
use aya_harness::config::{HarnessConfig, ModelRoles};
use aya_harness::executor::Executor;
use aya_harness::mcp::McpHub;
use aya_harness::orchestrator::Orchestrator;
use aya_harness::permission::{PermissionGate, PermissionGateConfig};
use aya_harness::provider::{ChatResponse, MockProvider, Provider, Usage};
use aya_harness::router_client::RouterClient;
use aya_harness::skills::SkillRegistry;
use aya_harness::storage::{Run, SqliteStorage, Storage};
use aya_harness::tools::{default_registry, Registry};
use aya_harness::AppState;

fn test_app(token: &str) -> (axum::Router, TempDir) {
    let provider = Arc::new(MockProvider::new(Vec::new()));
    test_app_with_provider(token, provider)
}

fn test_app_with_provider(token: &str, provider: Arc<dyn Provider>) -> (axum::Router, TempDir) {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    let db_path = dir.path().join("data").join("harness.sqlite");
    let storage: Arc<dyn Storage> = Arc::new(SqliteStorage::open(&db_path).unwrap());
    let config = HarnessConfig {
        host: "127.0.0.1".into(),
        port: 0,
        token: token.into(),
        router_url: "http://127.0.0.1:1/v1".into(),
        router_api_key: String::new(),
        data_dir: dir.path().join("data"),
        repo_dir: repo,
        request_timeout_secs: 1,
        max_steps: 4,
        executor_timeout_s: 5,
        models: ModelRoles::default(),
        planner_model: "codex".into(),
        brainstormer_model: "codex".into(),
        researcher_model: "gemini/gemini-3.5-flash-lite".into(),
        auditor_model: "codex".into(),
        critic_model: "codex".into(),
        max_parallel: 2,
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
        web_dir: dir.path().join("missing-web"),
        sandbox_url: String::new(),
        sandbox_token: String::new(),
        skills_prompt: String::new(),
    };
    let router = RouterClient::new(&config.router_url, &config.router_api_key, 1);
    let registry: Arc<Registry> = Arc::new(default_registry());
    let permission = Arc::new(PermissionGate::new(
        storage.clone(),
        PermissionGateConfig {
            enabled: false,
            aya_url: config.aya_url.clone(),
            callback_secret: String::new(),
            callback_secret_previous: String::new(),
            callback_timeout_s: 5,
            callback_max_attempts: 1,
            callback_rate_per_minute: 30,
        },
    ));
    let mut executor = Executor::new(
        storage.clone(),
        provider.clone(),
        registry.clone(),
        config.data_dir.clone(),
    );
    executor.set_permission_gate(permission.clone());
    let mut orchestrator = Orchestrator::new(
        storage.clone(),
        AgentRuntime::new(
            storage.clone(),
            provider,
            registry.clone(),
            config.data_dir.clone(),
        ),
        registry.clone(),
        Arc::new(config.clone()),
    );
    orchestrator.set_permission_gate(permission.clone());
    let orchestrator = Arc::new(orchestrator);
    let state = Arc::new(AppState {
        config,
        storage,
        router,
        registry,
        executor,
        orchestrator,
        permission,
        skills: Arc::new(SkillRegistry::default()),
        mcp: Arc::new(McpHub::empty()),
        cancellations: Arc::new(Mutex::new(HashMap::new())),
    });
    (aya_harness::router(state), dir)
}

async fn json_body(response: axum::response::Response) -> Value {
    let bytes = response.into_body().collect().await.unwrap().to_bytes();
    serde_json::from_slice(&bytes).unwrap()
}

async fn create_run(app: &axum::Router, task: &str) -> String {
    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/v1/harness/runs")
                .header("authorization", "Bearer secret")
                .header("content-type", "application/json")
                .body(Body::from(json!({"task": task}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::CREATED);
    json_body(response).await["run_id"]
        .as_str()
        .unwrap()
        .to_string()
}

#[tokio::test]
async fn health_is_public_and_storage_is_ok() {
    let (app, _dir) = test_app("secret");
    let response = app
        .oneshot(
            Request::builder()
                .uri("/health")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let body = json_body(response).await;
    assert_eq!(body["status"], "ok");
    assert_eq!(body["storage"], "ok");
    assert_eq!(body["auth"], "enabled");
    assert_eq!(body["executor_ready"], true);
}

#[tokio::test]
async fn protected_routes_require_token() {
    let (app, _dir) = test_app("secret");
    let response = app
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/v1/harness/runs")
                .header("content-type", "application/json")
                .body(Body::from(json!({"task": "x"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
}

#[tokio::test]
async fn run_lifecycle_is_persisted_and_listed() {
    let (app, _dir) = test_app("secret");
    let run_id = create_run(&app, "fix the failing test").await;

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/v1/harness/runs/{run_id}"))
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let run = json_body(response).await;
    assert_eq!(run["task"], "fix the failing test");
    assert_eq!(run["status"], "created");
    assert!(run["result"].is_null());

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/v1/harness/runs")
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let list = json_body(response).await;
    assert_eq!(list["runs"].as_array().unwrap().len(), 1);

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/v1/harness/runs/{run_id}/events"))
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let events = json_body(response).await;
    assert!(events
        .as_array()
        .unwrap()
        .iter()
        .any(|event| event["kind"] == "run.created"));

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/v1/harness/runs/{run_id}/plan"))
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let plan = json_body(response).await;
    assert!(plan["plan"].is_null());
    assert_eq!(plan["tasks"].as_array().unwrap().len(), 0);

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/v1/harness/runs/{run_id}/cancel"))
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    assert_eq!(json_body(response).await["status"], "cancelled");

    let response = app
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/v1/harness/runs/{run_id}/start"))
                .header("authorization", "Bearer secret")
                .header("content-type", "application/json")
                .body(Body::from(json!({}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn repo_status_reports_mount() {
    let (app, _dir) = test_app("secret");
    let response = app
        .oneshot(
            Request::builder()
                .uri("/v1/harness/repo")
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let body = json_body(response).await;
    assert_eq!(body["exists"], true);
    assert_eq!(body["writable"], true);
}

#[tokio::test]
async fn executor_runs_to_completion_and_persists_state() {
    let provider = Arc::new(MockProvider::new(vec![ChatResponse {
        content: "all good".into(),
        tool_calls: Vec::new(),
        usage: Usage {
            prompt_tokens: 11,
            completion_tokens: 4,
        },
    }]));
    let (app, _dir) = test_app_with_provider("secret", provider);
    let run_id = create_run(&app, "inspect the repository").await;

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/v1/harness/runs/{run_id}/start"))
                .header("authorization", "Bearer secret")
                .header("content-type", "application/json")
                .body(Body::from(json!({"max_steps": 3}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::ACCEPTED);

    let run = wait_for_terminal(&app, &run_id).await;
    assert_eq!(run["status"], "done");
    assert_eq!(run["result"]["text"], "all good");
    assert_eq!(run["result"]["steps"], 1);

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/v1/harness/runs/{run_id}/messages"))
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let messages = json_body(response).await;
    let rows = messages["messages"].as_array().unwrap();
    assert!(rows.len() >= 3);
    assert_eq!(rows[0]["role"], "system");
    assert_eq!(rows[1]["role"], "user");
    assert_eq!(rows[2]["role"], "assistant");

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/v1/harness/runs/{run_id}/usage"))
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let usage = json_body(response).await;
    assert_eq!(usage["usage"].as_array().unwrap().len(), 1);
    assert_eq!(usage["usage"][0]["prompt_tokens"], 11);

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/v1/harness/runs/{run_id}/start"))
                .header("authorization", "Bearer secret")
                .header("content-type", "application/json")
                .body(Body::from(json!({}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn executor_executes_tool_calls_and_records_them() {
    let provider = Arc::new(MockProvider::new(vec![
        ChatResponse {
            content: "<tool name=\"file_read\"><args>{\"path\": \"README.md\"}</args></tool>"
                .into(),
            tool_calls: Vec::new(),
            usage: Usage {
                prompt_tokens: 5,
                completion_tokens: 2,
            },
        },
        ChatResponse {
            content: "read the file".into(),
            tool_calls: Vec::new(),
            usage: Usage {
                prompt_tokens: 7,
                completion_tokens: 3,
            },
        },
    ]));
    let (app, dir) = test_app_with_provider("secret", provider);
    std::fs::write(dir.path().join("repo").join("README.md"), "hello harness").unwrap();
    let run_id = create_run(&app, "read README.md").await;

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/v1/harness/runs/{run_id}/start"))
                .header("authorization", "Bearer secret")
                .header("content-type", "application/json")
                .body(Body::from(json!({"max_steps": 4}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::ACCEPTED);

    let run = wait_for_terminal(&app, &run_id).await;
    assert_eq!(run["status"], "done");
    assert_eq!(run["result"]["tool_counts"]["file_read"], 1);

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/v1/harness/runs/{run_id}/tool_calls"))
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let calls = json_body(response).await;
    let rows = calls["tool_calls"].as_array().unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["tool"], "file_read");
    assert_eq!(rows[0]["status"], "ok");
    assert!(rows[0]["result"]
        .as_str()
        .unwrap()
        .contains("hello harness"));

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/v1/harness/runs/{run_id}/checkpoints"))
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let checkpoints = json_body(response).await;
    assert_eq!(checkpoints["checkpoints"].as_array().unwrap().len(), 1);
}

#[tokio::test]
async fn cancel_before_start_marks_run_cancelled() {
    let (app, _dir) = test_app("secret");
    let run_id = create_run(&app, "never started").await;

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/v1/harness/runs/{run_id}/cancel"))
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    assert_eq!(json_body(response).await["status"], "cancelled");

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/v1/harness/runs/{run_id}"))
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let run = json_body(response).await;
    assert_eq!(run["status"], "cancelled");
    assert!(run["result"]["error"].as_str().unwrap().contains("cancel"));

    let response = app
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/v1/harness/runs/{run_id}/start"))
                .header("authorization", "Bearer secret")
                .header("content-type", "application/json")
                .body(Body::from(json!({}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn git_read_endpoints_report_repository_state() {
    let (app, _dir) = test_app("secret");
    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/v1/harness/git/status")
                .header("authorization", "Bearer secret")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let body = json_body(response).await;
    assert!(body["command"].as_str().unwrap().contains("status"));
}

async fn wait_for_terminal(app: &axum::Router, run_id: &str) -> Value {
    wait_for(app, run_id, |status| status == "done" || status == "broken").await
}

async fn wait_for<F: Fn(&str) -> bool>(app: &axum::Router, run_id: &str, predicate: F) -> Value {
    for _ in 0..100 {
        let response = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri(format!("/v1/harness/runs/{run_id}"))
                    .header("authorization", "Bearer secret")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let run = json_body(response).await;
        if predicate(run["status"].as_str().unwrap_or("")) {
            return run;
        }
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    panic!("run {run_id} did not reach expected status");
}

#[tokio::test]
async fn storage_roundtrips_execution_records() {
    let dir = TempDir::new().unwrap();
    let db_path = dir.path().join("harness.sqlite");
    let storage = SqliteStorage::open(&db_path).unwrap();
    let mut run = Run::new("task");
    run.status = "running".into();
    storage.create_run(&run).unwrap();
    storage.append_message(&run.id, "system", "sys").unwrap();
    storage.append_message(&run.id, "user", "hi").unwrap();
    storage
        .record_tool_call(
            &run.id,
            "file_read",
            &json!({"path": "x"}),
            "ok",
            Some("data"),
            None,
            Some(5),
        )
        .unwrap();
    storage.record_usage(&run.id, "codex", 3, 2).unwrap();
    storage
        .append_checkpoint(&run.id, &json!({"step": 1}))
        .unwrap();
    assert_eq!(storage.list_messages(&run.id).unwrap().len(), 2);
    assert_eq!(storage.list_tool_calls(&run.id).unwrap().len(), 1);
    assert_eq!(storage.list_usage(&run.id).unwrap().len(), 1);
    assert_eq!(storage.list_checkpoints(&run.id).unwrap().len(), 1);
}
