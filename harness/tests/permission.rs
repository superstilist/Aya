//! Stage 6 — the harness must never approve an action on its own.

use std::sync::Arc;

use axum::extract::State;
use axum::http::{HeaderMap, StatusCode};
use axum::routing::post;
use axum::{Json, Router};
use hmac::{Hmac, Mac};
use serde_json::json;
use sha2::Sha256;
use tempfile::TempDir;

use aya_harness::permission::{
    Authorization, BreakMode, Capability, Decision, DecisionRequest, PermissionGate,
    PermissionGateConfig, PermissionRequest, Scope,
};
use aya_harness::storage::{PermissionGrant, PermissionRecord, Run, SqliteStorage, Storage};

fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|duration| duration.as_millis() as i64)
        .unwrap_or(0)
}

fn setup(enabled: bool) -> (PermissionGate, Arc<SqliteStorage>, TempDir) {
    let dir = TempDir::new().unwrap();
    let db_path = dir.path().join("data").join("harness.sqlite");
    let storage: Arc<SqliteStorage> = Arc::new(SqliteStorage::open(&db_path).unwrap());
    let gate = PermissionGate::new(
        storage.clone(),
        PermissionGateConfig {
            enabled,
            aya_url: "http://127.0.0.1:1".into(),
            callback_secret: "secret".into(),
            callback_secret_previous: String::new(),
            callback_timeout_s: 1,
            callback_max_attempts: 1,
            callback_rate_per_minute: 30,
        },
    );
    (gate, storage, dir)
}

fn request(run: &Run, tool: &str, capability: Capability) -> PermissionRequest {
    PermissionRequest {
        run_id: run.id.clone(),
        agent_id: "agent-1".into(),
        task_id: Some("task-1".into()),
        tool: tool.into(),
        args: json!({"message": "x", "api_key": "sk-secret"}),
        capability,
        scope: Scope::Once,
        reason: "test action".into(),
    }
}

fn pending_permission(run: &Run, tool: &str) -> PermissionRecord {
    PermissionRecord {
        id: "perm_test".into(),
        run_id: run.id.clone(),
        agent_id: "agent-1".into(),
        task_id: Some("task-1".into()),
        tool: tool.into(),
        args: json!({}),
        capability: "pc".into(),
        scope: "once".into(),
        reason: "test".into(),
        status: "pending".into(),
        decision: None,
        error: None,
        attempts: 0,
        created_at: now_ms(),
        decided_at: None,
    }
}

#[tokio::test]
async fn disabled_gate_denies_without_creating_a_request() {
    let (gate, storage, _dir) = setup(false);
    let run = Run::new("disabled");
    storage.create_run(&run).unwrap();

    let authorization = gate
        .authorize(request(&run, "git_commit", Capability::Pc))
        .await
        .unwrap();

    assert_eq!(authorization, Authorization::Deny);
    assert!(storage.list_permissions(&run.id).unwrap().is_empty());
    // The run is left untouched: nothing was paused.
    assert_eq!(
        storage.get_run(&run.id).unwrap().unwrap().status,
        "created"
    );
}

#[tokio::test]
async fn unreachable_callback_is_a_conservative_deny() {
    let (gate, storage, _dir) = setup(true);
    let run = Run::new("unreachable");
    storage.create_run(&run).unwrap();

    let authorization = gate
        .authorize(request(&run, "git_commit", Capability::Pc))
        .await
        .unwrap();

    assert_eq!(authorization, Authorization::Deny);
    let permissions = storage.list_permissions(&run.id).unwrap();
    assert_eq!(permissions.len(), 1);
    assert_eq!(permissions[0].status, "denied");
    assert!(permissions[0].error.is_some());
    // The run is released from waiting_permission.
    assert_eq!(
        storage.get_run(&run.id).unwrap().unwrap().status,
        "running"
    );
    let kinds: Vec<String> = storage
        .list_events(&run.id)
        .unwrap()
        .into_iter()
        .map(|event| event.kind)
        .collect();
    assert!(kinds.contains(&"permission.failed".to_string()));
    // Secret-looking arguments are masked before they are persisted.
    assert_eq!(permissions[0].args["api_key"], "[redacted]");
    assert_eq!(permissions[0].args["message"], "x");
}

#[tokio::test]
async fn always_grant_skips_the_callback() {
    let (gate, storage, _dir) = setup(true);
    storage
        .add_permission_grant(&PermissionGrant {
            id: "grant_1".into(),
            capability: "pc".into(),
            tool: "git_commit".into(),
            args_fingerprint: String::new(),
            scope: "always".into(),
            created_at: now_ms(),
            expires_at: None,
        })
        .unwrap();
    let run = Run::new("granted");
    storage.create_run(&run).unwrap();

    let authorization = gate
        .authorize(request(&run, "git_commit", Capability::Pc))
        .await
        .unwrap();

    assert_eq!(authorization, Authorization::Allow);
    assert!(storage.list_permissions(&run.id).unwrap().is_empty());
}

#[tokio::test]
async fn credentials_are_not_covered_by_a_pc_grant() {
    let (gate, storage, _dir) = setup(true);
    storage
        .add_permission_grant(&PermissionGrant {
            id: "grant_pc".into(),
            capability: "pc".into(),
            tool: "shell_exec".into(),
            args_fingerprint: String::new(),
            scope: "always".into(),
            created_at: now_ms(),
            expires_at: None,
        })
        .unwrap();
    let run = Run::new("separate");
    storage.create_run(&run).unwrap();

    let authorization = gate
        .authorize(request(&run, "shell_exec", Capability::Credentials))
        .await
        .unwrap();

    assert_eq!(authorization, Authorization::Deny);
}

#[tokio::test]
async fn session_grant_is_reused_after_a_decision() {
    let (gate, storage, _dir) = setup(true);
    let run = Run::new("session");
    storage.create_run(&run).unwrap();
    let permission = pending_permission(&run, "git_commit");
    storage.create_permission(&permission).unwrap();

    let decided = gate
        .decide(
            &permission.id,
            DecisionRequest {
                decision: Decision::Allow,
                scope: Scope::Session,
            },
        )
        .unwrap()
        .unwrap();
    assert_eq!(decided.status, "allowed");

    let authorization = gate
        .authorize(request(&run, "git_commit", Capability::Pc))
        .await
        .unwrap();
    assert_eq!(authorization, Authorization::Allow);
    // The session grant answered it without a second request.
    assert_eq!(storage.list_permissions(&run.id).unwrap().len(), 1);
}

#[tokio::test]
async fn always_decision_is_persisted_as_a_grant() {
    let (gate, storage, _dir) = setup(true);
    let run = Run::new("always");
    storage.create_run(&run).unwrap();
    let permission = pending_permission(&run, "git_commit");
    storage.create_permission(&permission).unwrap();

    gate.decide(
        &permission.id,
        DecisionRequest {
            decision: Decision::Allow,
            scope: Scope::Always,
        },
    )
    .unwrap();

    let grants = storage.list_permission_grants().unwrap();
    assert_eq!(grants.len(), 1);
    assert_eq!(grants[0].capability, "pc");
    assert_eq!(grants[0].tool, "git_commit");
}

#[tokio::test]
async fn break_decision_cancels_the_run() {
    let (gate, storage, _dir) = setup(true);
    let run = Run::new("break");
    storage.create_run(&run).unwrap();
    let permission = pending_permission(&run, "git_reset");
    storage.create_permission(&permission).unwrap();

    let decided = gate
        .decide(
            &permission.id,
            DecisionRequest {
                decision: Decision::Break,
                scope: Scope::Once,
            },
        )
        .unwrap()
        .unwrap();

    assert_eq!(decided.status, "cancelled");
    assert_eq!(storage.get_run(&run.id).unwrap().unwrap().status, "cancelled");
    assert_eq!(
        gate.break_mode(&run.id),
        Some(BreakMode::Instant)
    );
}

#[tokio::test]
async fn deny_decision_releases_the_run() {
    let (gate, storage, _dir) = setup(true);
    let run = Run::new("deny");
    storage.create_run(&run).unwrap();
    let permission = pending_permission(&run, "git_commit");
    storage.create_permission(&permission).unwrap();
    storage.set_run_status(&run.id, "waiting_permission").unwrap();

    let decided = gate
        .decide(
            &permission.id,
            DecisionRequest {
                decision: Decision::Deny,
                scope: Scope::Once,
            },
        )
        .unwrap()
        .unwrap();

    assert_eq!(decided.status, "denied");
    assert_eq!(storage.get_run(&run.id).unwrap().unwrap().status, "running");
}

#[tokio::test]
async fn unknown_permission_is_none() {
    let (gate, _storage, _dir) = setup(true);
    assert!(gate
        .decide(
            "perm_missing",
            DecisionRequest {
                decision: Decision::Allow,
                scope: Scope::Once,
            }
        )
        .unwrap()
        .is_none());
}

// --- real HTTP callback round trip ---------------------------------------

type HmacSha256 = Hmac<Sha256>;

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn signature_ok(headers: &HeaderMap, body: &str, secret: &str) -> bool {
    let read = |name: &str| {
        headers
            .get(name)
            .and_then(|value| value.to_str().ok())
            .map(str::to_string)
    };
    match (
        read("x-harness-timestamp"),
        read("x-harness-nonce"),
        read("x-harness-signature"),
    ) {
        (Some(timestamp), Some(nonce), Some(signature)) => {
            let mut mac = HmacSha256::new_from_slice(secret.as_bytes()).unwrap();
            mac.update(format!("{timestamp}.{nonce}.{body}").as_bytes());
            hex(&mac.finalize().into_bytes()) == signature
        }
        _ => false,
    }
}

async fn callback_allow(
    State(secret): State<String>,
    headers: HeaderMap,
    body: String,
) -> Result<Json<serde_json::Value>, StatusCode> {
    if !signature_ok(&headers, &body, &secret) {
        return Err(StatusCode::UNAUTHORIZED);
    }
    Ok(Json(json!({"decision": "allow", "scope": "session"})))
}

async fn callback_deny(
    State(secret): State<String>,
    headers: HeaderMap,
    body: String,
) -> Result<Json<serde_json::Value>, StatusCode> {
    if !signature_ok(&headers, &body, &secret) {
        return Err(StatusCode::UNAUTHORIZED);
    }
    Ok(Json(json!({"decision": "deny", "scope": "once"})))
}

#[tokio::test]
async fn callback_allow_resumes_the_run() {
    let dir = TempDir::new().unwrap();
    let db_path = dir.path().join("data").join("harness.sqlite");
    let storage: Arc<SqliteStorage> = Arc::new(SqliteStorage::open(&db_path).unwrap());
    let run = Run::new("callback allow");
    storage.create_run(&run).unwrap();

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let app = Router::new()
        .route("/v1/harness/callback", post(callback_allow))
        .with_state("secret".to_string());
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

    let gate = PermissionGate::new(
        storage.clone(),
        PermissionGateConfig {
            enabled: true,
            aya_url: format!("http://{addr}"),
            callback_secret: "secret".into(),
            callback_secret_previous: String::new(),
            callback_timeout_s: 5,
            callback_max_attempts: 1,
            callback_rate_per_minute: 30,
        },
    );

    let authorization = gate
        .authorize(request(&run, "git_commit", Capability::Pc))
        .await
        .unwrap();
    assert_eq!(authorization, Authorization::Allow);

    let permissions = storage.list_permissions(&run.id).unwrap();
    assert_eq!(permissions.len(), 1);
    assert_eq!(permissions[0].status, "allowed");
    assert_eq!(storage.get_run(&run.id).unwrap().unwrap().status, "running");
    server.abort();
}

#[tokio::test]
async fn callback_deny_refuses_the_action() {
    let dir = TempDir::new().unwrap();
    let db_path = dir.path().join("data").join("harness.sqlite");
    let storage: Arc<SqliteStorage> = Arc::new(SqliteStorage::open(&db_path).unwrap());
    let run = Run::new("callback deny");
    storage.create_run(&run).unwrap();

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let app = Router::new()
        .route("/v1/harness/callback", post(callback_deny))
        .with_state("secret".to_string());
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

    let gate = PermissionGate::new(
        storage.clone(),
        PermissionGateConfig {
            enabled: true,
            aya_url: format!("http://{addr}"),
            callback_secret: "secret".into(),
            callback_secret_previous: String::new(),
            callback_timeout_s: 5,
            callback_max_attempts: 1,
            callback_rate_per_minute: 30,
        },
    );

    let authorization = gate
        .authorize(request(&run, "git_commit", Capability::Pc))
        .await
        .unwrap();
    assert_eq!(authorization, Authorization::Deny);

    let permissions = storage.list_permissions(&run.id).unwrap();
    assert_eq!(permissions[0].status, "denied");
    assert_eq!(storage.get_run(&run.id).unwrap().unwrap().status, "running");
    server.abort();
}

#[tokio::test]
async fn user_controlled_run_waits_for_decision_without_calling_aya() {
    let dir = TempDir::new().unwrap();
    let storage: Arc<dyn Storage> =
        Arc::new(SqliteStorage::open(&dir.path().join("perm-user.sqlite")).unwrap());
    let mut run = Run::new("web ui run");
    run.metadata = json!({"permission_mode": "user", "source": "web_ui"});
    storage.create_run(&run).unwrap();

    let hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let hits_for_route = hits.clone();
    let stub = axum::Router::new().route(
        "/v1/harness/callback",
        axum::routing::post(move || {
            let hits = hits_for_route.clone();
            async move {
                hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                axum::Json(json!({"decision": "deny", "scope": "once"}))
            }
        }),
    );
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        axum::serve(listener, stub).await.unwrap();
    });

    // Notice `enabled: false`: user-controlled Web UI runs must still ask the
    // user in chat and wait for `/decision`, never auto-deny and never call Aya.
    let gate = Arc::new(PermissionGate::new(
        storage.clone(),
        PermissionGateConfig {
            enabled: false,
            aya_url: format!("http://{addr}"),
            callback_secret: String::new(),
            callback_secret_previous: String::new(),
            callback_timeout_s: 5,
            callback_max_attempts: 1,
            callback_rate_per_minute: 30,
        },
    ));

    let gate_task = gate.clone();
    let run_for_task = run.clone();
    let auth_handle = tokio::spawn(async move {
        gate_task
            .authorize(request(&run_for_task, "shell_exec", Capability::Pc))
            .await
            .unwrap()
    });

    // Wait for the permission record to appear as `pending`.
    let mut perm_id = String::new();
    for _ in 0..30 {
        let perms = storage.list_permissions(&run.id).unwrap();
        if let Some(first) = perms.first() {
            perm_id = first.id.clone();
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    assert!(!perm_id.is_empty());
    assert_eq!(storage.get_run(&run.id).unwrap().unwrap().status, "waiting_permission");
    assert_eq!(hits.load(std::sync::atomic::Ordering::SeqCst), 0);

    gate.decide(
        &perm_id,
        DecisionRequest {
            decision: Decision::Allow,
            scope: Scope::Once,
        },
    )
    .unwrap();

    let authorization = auth_handle.await.unwrap();
    assert_eq!(authorization, Authorization::Allow);
    assert_eq!(hits.load(std::sync::atomic::Ordering::SeqCst), 0);
    server.abort();
}

