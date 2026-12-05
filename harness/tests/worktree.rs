//! Git-worktree isolation tests: independent checkouts and safe integration.

use std::path::Path;

use tempfile::TempDir;

use aya_harness::worktree::WorktreeManager;

fn git(repo: &Path, args: &[&str]) -> String {
    let output = std::process::Command::new("git")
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

fn init_repo() -> (TempDir, std::path::PathBuf) {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    git(&repo, &["init", "-q"]);
    git(&repo, &["config", "user.email", "aya@example.com"]);
    git(&repo, &["config", "user.name", "Aya"]);
    std::fs::write(repo.join("file.txt"), "base\n").unwrap();
    git(&repo, &["add", "."]);
    git(&repo, &["commit", "-q", "-m", "init"]);
    (dir, repo)
}

fn read_text(repo: &Path) -> String {
    // Windows may check files out with CRLF; the test cares about content.
    std::fs::read_to_string(repo.join("file.txt"))
        .unwrap()
        .replace("\r\n", "\n")
}

#[test]
fn detects_git_and_plain_directories() {
    let (_dir, repo) = init_repo();
    let manager = WorktreeManager::new(repo.clone(), repo.parent().unwrap().to_path_buf());
    assert!(manager.is_git_repo().unwrap());

    let plain = TempDir::new().unwrap();
    let manager = WorktreeManager::new(plain.path().to_path_buf(), plain.path().to_path_buf());
    assert!(!manager.is_git_repo().unwrap());
}

#[test]
fn worktree_creation_is_idempotent() {
    let (_dir, repo) = init_repo();
    let manager = WorktreeManager::new(repo.clone(), repo.parent().unwrap().to_path_buf());
    let first = manager.create("run_1", "t1").unwrap();
    assert_eq!(first.branch, "aya/run_1/t1");
    assert!(first.path.exists());
    let second = manager.create("run_1", "t1").unwrap();
    assert_eq!(first.branch, second.branch);
    assert_eq!(first.path, second.path);
    assert!(manager.list("run_1").iter().any(|item| item.task_id == "t1"));
}

#[test]
fn conflicting_worktree_changes_are_reported_not_forced() {
    let (_dir, repo) = init_repo();
    let manager = WorktreeManager::new(repo.clone(), repo.parent().unwrap().to_path_buf());

    let first = manager.create("run_conflict", "t1").unwrap();
    std::fs::write(first.path.join("file.txt"), "one\n").unwrap();
    git(&first.path, &["add", "."]);
    git(&first.path, &["commit", "-q", "-m", "one"]);

    // Second worktree branches from the same base commit.
    let second = manager.create("run_conflict", "t2").unwrap();
    std::fs::write(second.path.join("file.txt"), "two\n").unwrap();
    git(&second.path, &["add", "."]);
    git(&second.path, &["commit", "-q", "-m", "two"]);

    let merged = manager.integrate(&first).unwrap();
    assert!(merged.merged);
    assert!(merged.commit.is_some());
    assert_eq!(read_text(&repo), "one\n");

    let conflict = manager.integrate(&second).unwrap();
    assert!(!conflict.merged);
    assert!(conflict.conflict.as_ref().unwrap().contains("merge"));
    assert_eq!(conflict.conflict_files, vec!["file.txt".to_string()]);
    // The aborted merge leaves the winning side untouched.
    assert_eq!(read_text(&repo), "one\n");

    manager.remove(&first).unwrap();
    manager.remove(&second).unwrap();
    assert!(manager.list("run_conflict").is_empty());
}
