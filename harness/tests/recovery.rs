//! Stage 11 gate: a harness restart must never leave a run wedged in
//! `running`/`waiting_permission` and must close orphaned permission requests.

use serde_json::json;
use tempfile::TempDir;

use aya_harness::recover_interrupted_runs;
use aya_harness::storage::{PermissionRecord, Run, SqliteStorage, Storage};

fn permission(run_id: &str, status: &str) -> PermissionRecord {
    PermissionRecord {
        id: format!("perm_{run_id}"),
        run_id: run_id.into(),
        agent_id: String::new(),
        task_id: None,
        tool: "file_write".into(),
        args: json!({"path": "src/main.rs"}),
        capability: "write".into(),
        scope: "once".into(),
        reason: "test".into(),
        status: status.into(),
        decision: None,
        error: None,
        attempts: 0,
        created_at: 1,
        decided_at: None,
    }
}

#[test]
fn restart_recovers_running_runs_and_denies_pending_permissions() {
    let dir = TempDir::new().unwrap();
    let storage = SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap();

    let running = Run::new("finish the refactor");
    storage.create_run(&running).unwrap();
    storage.set_run_status(&running.id, "running").unwrap();

    let waiting = Run::new("waiting task");
    storage.create_run(&waiting).unwrap();
    storage.set_run_status(&waiting.id, "waiting_permission").unwrap();
    storage.create_permission(&permission(&waiting.id, "pending")).unwrap();

    let done = Run::new("finished");
    storage.create_run(&done).unwrap();
    storage.set_run_status(&done.id, "done").unwrap();

    recover_interrupted_runs(&storage).unwrap();

    assert_eq!(storage.get_run(&running.id).unwrap().unwrap().status, "created");
    assert_eq!(storage.get_run(&waiting.id).unwrap().unwrap().status, "created");
    assert_eq!(storage.get_run(&done.id).unwrap().unwrap().status, "done");

    let pending = storage.list_permissions_with_status("pending").unwrap();
    assert!(pending.is_empty(), "orphaned permissions must be denied");
    let denied = storage.list_permissions_with_status("denied").unwrap();
    assert_eq!(denied.len(), 1);
    assert_eq!(denied[0].run_id, waiting.id);

    for run_id in [&running.id, &waiting.id] {
        let events = storage.list_events(run_id).unwrap();
        let recovered = events
            .iter()
            .find(|event| event.kind == "run.recovered")
            .expect("run.recovered must be recorded");
        assert_eq!(recovered.payload["reason"].as_str().is_some(), true);
    }

    // Idempotent: a second restart must not duplicate events or touch done runs.
    let before = storage.list_events(&running.id).unwrap().len();
    recover_interrupted_runs(&storage).unwrap();
    assert_eq!(storage.list_events(&running.id).unwrap().len(), before);
    assert_eq!(storage.get_run(&done.id).unwrap().unwrap().status, "done");
}

#[test]
fn restart_preserves_phase_metadata_for_resume() {
    let dir = TempDir::new().unwrap();
    let storage = SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap();
    let mut run = Run::new("orchestrated task");
    run.metadata = json!({"orchestration": {"phase": "execute"}});
    storage.create_run(&run).unwrap();
    storage.set_run_status(&run.id, "running").unwrap();

    recover_interrupted_runs(&storage).unwrap();

    let recovered = storage.get_run(&run.id).unwrap().unwrap();
    assert_eq!(recovered.status, "created");
    assert_eq!(
        recovered.metadata["orchestration"]["phase"],
        json!("execute"),
        "phase metadata is how the orchestrator resumes without repeating work"
    );
}
