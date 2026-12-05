use aya_harness::storage::{Run, SqliteStorage, Storage};
use serde_json::json;
use tempfile::TempDir;

#[test]
fn run_persists_across_reopen() {
    let dir = TempDir::new().unwrap();
    let path = dir.path().join("harness.sqlite");
    let run = Run::new("inspect repository");

    {
        let store = SqliteStorage::open(&path).unwrap();
        store.create_run(&run).unwrap();
        store.set_run_status(&run.id, "running").unwrap();
        store
            .set_run_result(&run.id, &serde_json::json!({"text": "done", "steps": 2}))
            .unwrap();
    }

    let store = SqliteStorage::open(&path).unwrap();
    let loaded = store.get_run(&run.id).unwrap().expect("run persisted");
    assert_eq!(loaded.id, run.id);
    assert_eq!(loaded.task, "inspect repository");
    assert_eq!(loaded.status, "running");
    assert_eq!(loaded.result["text"], "done");
    assert_eq!(loaded.result["steps"], 2);
    assert!(store
        .list_runs(10)
        .unwrap()
        .iter()
        .any(|item| item.id == run.id));
}

#[test]
fn events_are_sequential_per_run() {
    let dir = TempDir::new().unwrap();
    let store = SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap();
    let run = Run::new("task with events");
    store.create_run(&run).unwrap();

    store
        .append_event(&run.id, "step.started", &serde_json::json!({"step": 1}))
        .unwrap();
    store
        .append_event(&run.id, "step.finished", &serde_json::json!({"step": 1}))
        .unwrap();

    let events = store.list_events(&run.id).unwrap();
    let seqs: Vec<i64> = events.iter().map(|event| event.seq).collect();
    assert!(seqs.contains(&1));
    assert!(seqs.contains(&2));
    assert!(events.iter().any(|event| event.kind == "run.created"));
    assert!(events.iter().any(|event| event.kind == "step.started"));
}

#[test]
fn events_after_returns_only_new_rows() {
    let dir = TempDir::new().unwrap();
    let store = SqliteStorage::open(&dir.path().join("harness.sqlite")).unwrap();
    let run = Run::new("task for sse tailing");
    store.create_run(&run).unwrap();

    let existing = store.list_events(&run.id).unwrap();
    let after = existing.iter().map(|event| event.id).max().unwrap_or(0);
    store
        .append_event(&run.id, "custom.event", &json!({"n": 1}))
        .unwrap();

    let newer = store.list_events_after(&run.id, after).unwrap();
    assert_eq!(newer.len(), 1);
    assert_eq!(newer[0].kind, "custom.event");
    assert!(newer[0].id > after);
    assert!(store
        .list_events_after(&run.id, newer[0].id)
        .unwrap()
        .is_empty());
}
