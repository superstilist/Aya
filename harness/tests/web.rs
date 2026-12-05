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

fn test_app(token: &str, web_dir: std::path::PathBuf) -> (axum::Router, TempDir) {
    let provider = Arc::new(MockProvider::new(Vec::new()));
    test_app_with_provider(token, web_dir, provider)
}

fn test_app_with_provider(
    token: &str,
    web_dir: std::path::PathBuf,
    provider: Arc<dyn Provider>,
) -> (axum::Router, TempDir) {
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
        web_dir,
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

fn web_dir_with_index() -> (std::path::PathBuf, TempDir) {
    let dir = TempDir::new().unwrap();
    let web = dir.path().join("dist");
    std::fs::create_dir_all(web.join("assets")).unwrap();
    std::fs::write(web.join("index.html"), "<div id=\"root\">aya-harness-ui</div>").unwrap();
    std::fs::write(web.join("assets").join("app.js"), "console.log('ui');").unwrap();
    (web, dir)
}

#[tokio::test]
async fn web_runs_endpoint_mirrors_the_rest_api() {
    let (web, _keep) = web_dir_with_index();
    let (app, _dir) = test_app("", web);

    let listed = app
        .clone()
        .oneshot(Request::builder().uri("/api/runs").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(listed.status(), StatusCode::OK);
    assert_eq!(json_body(listed).await["runs"].as_array().unwrap().len(), 0);

    let created = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/runs")
                .header("content-type", "application/json")
                .body(Body::from(json!({"task": "via web"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(created.status(), StatusCode::CREATED);
    let run_id = json_body(created).await["run_id"].as_str().unwrap().to_string();

    let listed = app
        .clone()
        .oneshot(Request::builder().uri("/api/runs").body(Body::empty()).unwrap())
        .await
        .unwrap();
    let runs = json_body(listed).await["runs"].as_array().unwrap().clone();
    assert_eq!(runs.len(), 1);
    assert_eq!(runs[0]["id"], run_id);

    let detail = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/api/runs/{run_id}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(detail.status(), StatusCode::OK);
    assert_eq!(json_body(detail).await["task"], "via web");
}

#[tokio::test]
async fn web_permissions_and_grants_endpoints_are_available() {
    let (web, _keep) = web_dir_with_index();
    let (app, _dir) = test_app("", web);

    let pending = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/permissions?status=pending")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(pending.status(), StatusCode::OK);
    assert_eq!(json_body(pending).await["permissions"].as_array().unwrap().len(), 0);

    let grants = app
        .clone()
        .oneshot(Request::builder().uri("/api/grants").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(grants.status(), StatusCode::OK);
    assert_eq!(json_body(grants).await["grants"].as_array().unwrap().len(), 0);
}

#[tokio::test]
async fn web_permissions_list_supports_status_all() {
    let (web, _keep) = web_dir_with_index();
    let (app, _dir) = test_app("", web);
    let response = app
        .oneshot(
            Request::builder()
                .uri("/api/permissions?status=all")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    assert!(json_body(response).await["permissions"].is_array());
}

#[tokio::test]
async fn static_spa_is_served_with_history_fallback() {
    let (web, _keep) = web_dir_with_index();
    let (app, _dir) = test_app("", web);

    let root = app
        .clone()
        .oneshot(Request::builder().uri("/").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(root.status(), StatusCode::OK);
    let html = String::from_utf8(
        root.into_body().collect().await.unwrap().to_bytes().to_vec(),
    )
    .unwrap();
    assert!(html.contains("aya-harness-ui"));

    let asset = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/assets/app.js")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(asset.status(), StatusCode::OK);
    let js = String::from_utf8(
        asset.into_body().collect().await.unwrap().to_bytes().to_vec(),
    )
    .unwrap();
    assert!(js.contains("ui"));

    // Any unknown path is answered by index.html so client-side routing works.
    let deep = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/runs/anything/else")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(deep.status(), StatusCode::OK);
    let deep_html = String::from_utf8(
        deep.into_body().collect().await.unwrap().to_bytes().to_vec(),
    )
    .unwrap();
    assert!(deep_html.contains("aya-harness-ui"));
}

#[tokio::test]
async fn unknown_api_paths_are_not_served_the_spa() {
    let (web, _keep) = web_dir_with_index();
    let (app, _dir) = test_app("", web);
    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/definitely/missing")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::NOT_FOUND);
    assert_eq!(json_body(response).await["error"], "not found");

    // Non-API deep links still fall back to index.html.
    let spa = app
        .oneshot(
            Request::builder()
                .uri("/runs/deep/link")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(spa.status(), StatusCode::OK);
}

#[tokio::test]
async fn sse_stream_requires_run_id() {
    let (web, _keep) = web_dir_with_index();
    let (app, _dir) = test_app("", web);
    let response = app
        .oneshot(Request::builder().uri("/api/events").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn sse_stream_emits_existing_events() {
    let (web, _keep) = web_dir_with_index();
    let (app, _dir) = test_app("", web);

    let created = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/runs")
                .header("content-type", "application/json")
                .body(Body::from(json!({"task": "stream me"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let run_id = json_body(created).await["run_id"].as_str().unwrap().to_string();

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/api/events?run_id={run_id}&after=0"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    assert!(response
        .headers()
        .get("content-type")
        .and_then(|value| value.to_str().ok())
        .unwrap_or("")
        .starts_with("text/event-stream"));

    let mut body = response.into_body();
    let mut seen = String::new();
    // Two events exist right after creation (run.created + one persisted row).
    for _ in 0..8 {
        let frame = tokio::time::timeout(std::time::Duration::from_secs(10), body.frame())
            .await
            .expect("sse stream timed out")
            .expect("sse stream ended")
            .expect("sse stream error");
        if let Some(data) = frame.data_ref() {
            seen.push_str(&String::from_utf8_lossy(data));
        }
        if seen.contains("run.created") {
            break;
        }
    }
    assert!(seen.contains("data:"), "no data frame received: {seen:?}");
    assert!(
        seen.contains("run.created"),
        "expected run.created in stream: {seen:?}"
    );
}

#[test]
fn storage_event_tail_helper_is_available_to_the_stream() {
    let dir = TempDir::new().unwrap();
    let store = SqliteStorage::open(&dir.path().join("web.sqlite")).unwrap();
    let run = Run::new("web");
    store.create_run(&run).unwrap();
    store
        .append_event(&run.id, "web.event", &json!({"ok": true}))
        .unwrap();
    let all = store.list_events_after(&run.id, 0).unwrap();
    assert!(!all.is_empty());
    assert_eq!(all.last().unwrap().kind, "web.event");
}

#[tokio::test]
async fn chat_follow_up_message_runs_next_turn_with_history() {
    let (web, _keep) = web_dir_with_index();
    let provider = Arc::new(MockProvider::new(vec![
        ChatResponse {
            content: "first reply".into(),
            tool_calls: Vec::new(),
            usage: Usage {
                prompt_tokens: 10,
                completion_tokens: 5,
            },
        },
        ChatResponse {
            content: "second reply".into(),
            tool_calls: Vec::new(),
            usage: Usage {
                prompt_tokens: 20,
                completion_tokens: 6,
            },
        },
    ]));
    let (app, _dir) = test_app_with_provider("", web, provider);

    let created = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/runs")
                .header("content-type", "application/json")
                .body(Body::from(json!({"task": "hello agent"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let run_id = json_body(created).await["run_id"].as_str().unwrap().to_string();

    let started = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/api/runs/{run_id}/start"))
                .header("content-type", "application/json")
                .body(Body::from(json!({"mode": "executor"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(started.status(), StatusCode::ACCEPTED);

    // Wait for turn 1 to finish.
    for _ in 0..40 {
        let r = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri(format!("/api/runs/{run_id}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        if json_body(r).await["status"] == "done" {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
    }

    let follow = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/api/runs/{run_id}/messages"))
                .header("content-type", "application/json")
                .body(Body::from(json!({"content": "and now step two"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(follow.status(), StatusCode::ACCEPTED);

    for _ in 0..40 {
        let r = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri(format!("/api/runs/{run_id}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let body = json_body(r).await;
        if body["status"] == "done" && body["result"]["text"] == "second reply" {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
    }

    let msgs = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/api/runs/{run_id}/messages"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let messages = json_body(msgs).await["messages"].as_array().unwrap().clone();
    let contents: Vec<&str> = messages
        .iter()
        .filter_map(|m| m["content"].as_str())
        .collect();
    assert!(contents.contains(&"hello agent"));
    assert!(contents.contains(&"first reply"));
    assert!(contents.contains(&"and now step two"));
    assert!(contents.contains(&"second reply"));
}

#[tokio::test]
async fn web_repo_and_models_endpoints_are_exposed() {
    let (web, _keep) = web_dir_with_index();
    let (app, _dir) = test_app("", web);
    let repo = app
        .clone()
        .oneshot(Request::builder().uri("/api/repo").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(repo.status(), StatusCode::OK);
    assert_eq!(json_body(repo).await["exists"], true);

    let models = app
        .oneshot(
            Request::builder()
                .uri("/api/models")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(models.status(), StatusCode::OK);
    assert!(json_body(models).await["roles"]["code"].is_string());
}

#[tokio::test]
async fn aya_can_post_comment_to_chat_without_starting_turn() {
    let (web, _keep) = web_dir_with_index();
    let (app, _dir) = test_app("", web);

    let created = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/runs")
                .header("content-type", "application/json")
                .body(Body::from(json!({"task": "initial task"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let run_id = json_body(created).await["run_id"].as_str().unwrap().to_string();

    let posted = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/api/runs/{run_id}/messages"))
                .header("content-type", "application/json")
                .body(Body::from(
                    json!({
                        "content": "Please check tests too",
                        "sender": "aya",
                        "trigger_agent": false
                    })
                    .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(posted.status(), StatusCode::OK);
    assert_eq!(json_body(posted).await["posted"], true);

    let msgs = app
        .oneshot(
            Request::builder()
                .uri(format!("/api/runs/{run_id}/messages"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let messages = json_body(msgs).await["messages"].as_array().unwrap().clone();
    assert!(messages
        .iter()
        .any(|m| m["content"] == "[Aya] Please check tests too"));
}

#[tokio::test]
async fn web_skills_and_mcp_endpoints_are_exposed() {
    let (web, _keep) = web_dir_with_index();
    let (app, _dir) = test_app("", web);

    let skills = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/skills")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(skills.status(), StatusCode::OK);
    let skills_body = json_body(skills).await;
    assert!(skills_body["skills"].is_array());
    assert!(skills_body["plugins"].is_array());
    assert!(skills_body["roots"].is_array());

    let mcp = app
        .oneshot(
            Request::builder()
                .uri("/api/mcp")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(mcp.status(), StatusCode::OK);
    let mcp_body = json_body(mcp).await;
    assert!(mcp_body["servers"].is_array());
    assert!(mcp_body["tools"].is_array());
}

#[tokio::test]
async fn web_files_and_run_delete_endpoints_work() {
    let (web, _keep) = web_dir_with_index();
    let (app, dir) = test_app("", web);
    std::fs::write(dir.path().join("repo/hello.rs"), "fn main() {}\n").unwrap();

    let files = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/files?q=hello")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(files.status(), StatusCode::OK);
    let files_body = json_body(files).await;
    assert_eq!(files_body["files"][0], "hello.rs");

    let created = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/runs")
                .header("content-type", "application/json")
                .body(Body::from(json!({"task": "delete me"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let run_id = json_body(created).await["run_id"].as_str().unwrap().to_string();

    let deleted = app
        .clone()
        .oneshot(
            Request::builder()
                .method("DELETE")
                .uri(format!("/api/runs/{run_id}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(deleted.status(), StatusCode::OK);

    let after = app
        .oneshot(
            Request::builder()
                .uri(format!("/api/runs/{run_id}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(after.status(), StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn web_tree_file_terminal_and_git_accept_reject_work() {
    let (web, _keep) = web_dir_with_index();
    let (app, dir) = test_app("", web);
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(repo.join("src")).unwrap();
    std::fs::write(repo.join("src/app.py"), "print('v1')\n").unwrap();

    // Initialize a real git repo in temp dir for accept/reject testing
    let git = |args: &[&str]| {
        let out = std::process::Command::new("git")
            .args(args)
            .current_dir(&repo)
            .output()
            .unwrap();
        assert!(out.status.success(), "{:?}: {}", args, String::from_utf8_lossy(&out.stderr));
    };
    git(&["init"]);
    git(&["config", "user.email", "test@aya.local"]);
    git(&["config", "user.name", "Aya Test"]);
    git(&["add", "."]);
    git(&["commit", "-m", "init"]);

    // Modify tracked file + create untracked file
    std::fs::write(repo.join("src/app.py"), "print('v2')\n").unwrap();
    std::fs::write(repo.join("scratch.txt"), "temp\n").unwrap();

    let tree = app
        .clone()
        .oneshot(Request::builder().uri("/api/tree").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(tree.status(), StatusCode::OK);
    let tree_json = json_body(tree).await;
    assert!(tree_json["entries"].as_array().unwrap().iter().any(|e| e["name"] == "src"));

    let file = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/file?path=src/app.py")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(file.status(), StatusCode::OK);
    assert!(json_body(file).await["content"].as_str().unwrap().contains("v2"));

    let term = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/terminal/exec")
                .header("content-type", "application/json")
                .body(Body::from(json!({"command": "echo TERM_STREAM_OK"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(term.status(), StatusCode::OK);
    let term_bytes = term.into_body().collect().await.unwrap().to_bytes();
    let term_text = String::from_utf8_lossy(&term_bytes);
    assert!(term_text.contains("TERM_STREAM_OK"), "{term_text}");
    assert!(term_text.contains("\"type\":\"exit\""), "{term_text}");

    // Reject untracked file -> deleted
    let rej_untracked = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/git/reject")
                .header("content-type", "application/json")
                .body(Body::from(json!({"path": "scratch.txt"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(rej_untracked.status(), StatusCode::OK);
    assert!(!repo.join("scratch.txt").exists());

    // Accept tracked file -> staged, then reject -> reverted to v1
    let acc = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/git/accept")
                .header("content-type", "application/json")
                .body(Body::from(json!({"path": "src/app.py"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(acc.status(), StatusCode::OK);

    let rej = app
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/git/reject")
                .header("content-type", "application/json")
                .body(Body::from(json!({"path": "src/app.py"}).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(rej.status(), StatusCode::OK);
    assert_eq!(
        std::fs::read_to_string(repo.join("src/app.py"))
            .unwrap()
            .replace("\r\n", "\n"),
        "print('v1')\n"
    );
}
