//! Optional git-worktree isolation for parallel executors.
//!
//! Two executors must never edit the same working tree. Tasks that opt into
//! `isolation: "worktree"` get their own checkout and branch; the orchestrator
//! integrates those branches one at a time and treats a merge conflict as a
//! real, recorded outcome instead of silently overwriting work.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use crate::error::HarnessError;

#[derive(Debug, Clone)]
pub struct Worktree {
    pub run_id: String,
    pub task_id: String,
    pub branch: String,
    pub path: PathBuf,
}

#[derive(Debug, Clone)]
pub struct IntegrationOutcome {
    pub merged: bool,
    pub commit: Option<String>,
    pub conflict: Option<String>,
    pub conflict_files: Vec<String>,
    pub stdout: String,
    pub stderr: String,
}

impl IntegrationOutcome {
    pub fn is_success(&self) -> bool {
        self.merged
    }
}

pub struct WorktreeManager {
    repo: PathBuf,
    root: PathBuf,
}

impl WorktreeManager {
    pub fn new(repo: PathBuf, data_dir: PathBuf) -> Self {
        Self {
            repo,
            root: data_dir.join("worktrees"),
        }
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    pub fn path(&self, run_id: &str, task_id: &str) -> PathBuf {
        self.root.join(run_id).join(task_id)
    }

    pub fn is_git_repo(&self) -> Result<bool, HarnessError> {
        if !self.repo.exists() {
            return Ok(false);
        }
        let outcome = self.git(&["rev-parse", "--is-inside-work-tree"], &self.repo)?;
        Ok(outcome.stdout.trim() == "true")
    }

    /// Create a clean checkout for one task. Idempotent across restarts.
    pub fn create(&self, run_id: &str, task_id: &str) -> Result<Worktree, HarnessError> {
        if !self.is_git_repo()? {
            return Err(HarnessError::Execution(
                "worktree isolation requires a git repository".into(),
            ));
        }
        let branch = format!("aya/{run_id}/{task_id}");
        let path = self.path(run_id, task_id);
        if path.exists() {
            // Clear a stale registration before recreating the checkout.
            let _ = self.git(
                &["worktree", "remove", "--force", &path.display().to_string()],
                &self.repo,
            );
            let _ = fs::remove_dir_all(&path);
            let _ = self.git(&["worktree", "prune"], &self.repo);
        }
        // A stale branch from an earlier attempt must not block re-creation.
        let _ = self.git(&["branch", "-D", &branch], &self.repo);

        fs::create_dir_all(path.parent().unwrap_or(&self.root)).map_err(|error| {
            HarnessError::Internal(format!(
                "create worktree parent {}: {error}",
                path.display()
            ))
        })?;
        let outcome = self.git(
            &["worktree", "add", "--detach", &path.display().to_string(), "HEAD"],
            &self.repo,
        )?;
        if !outcome.status_success() {
            return Err(HarnessError::Execution(format!(
                "git worktree add failed: {outcome}"
            )));
        }
        let branch_outcome = self.git(
            &["switch", "-c", &branch],
            &path,
        )?;
        if !branch_outcome.status_success() {
            return Err(HarnessError::Execution(format!(
                "git switch -c {branch} failed: {branch_outcome}"
            )));
        }
        Ok(Worktree {
            run_id: run_id.to_string(),
            task_id: task_id.to_string(),
            branch,
            path,
        })
    }

    /// Merge a task branch into the repository's current branch.
    /// Conflicts abort the merge and are reported, never forced.
    pub fn integrate(&self, worktree: &Worktree) -> Result<IntegrationOutcome, HarnessError> {
        if !self.repo.exists() {
            return Err(HarnessError::Execution(
                "repository does not exist".into(),
            ));
        }
        let merge = self.git(
            &["merge", "--no-ff", "--no-edit", &worktree.branch],
            &self.repo,
        )?;
        if merge.status_success() {
            let commit = self
                .git(&["rev-parse", "HEAD"], &self.repo)
                .ok()
                .map(|value| value.stdout.trim().to_string())
                .filter(|value| !value.is_empty());
            return Ok(IntegrationOutcome {
                merged: true,
                commit,
                conflict: None,
                conflict_files: Vec::new(),
                stdout: merge.stdout.clone(),
                stderr: merge.stderr.clone(),
            });
        }
        let conflict_files = self.conflict_files()?;
        let _ = self.git(&["merge", "--abort"], &self.repo);
        let message = if merge.stderr.trim().is_empty() {
            merge.stdout.trim()
        } else {
            merge.stderr.trim()
        };
        Ok(IntegrationOutcome {
            merged: false,
            commit: None,
            conflict: Some(message.to_string()),
            conflict_files,
            stdout: merge.stdout,
            stderr: merge.stderr,
        })
    }

    pub fn remove(&self, worktree: &Worktree) -> Result<(), HarnessError> {
        let _ = self.git(
            &[
                "worktree",
                "remove",
                "--force",
                &worktree.path.display().to_string(),
            ],
            &self.repo,
        );
        let _ = fs::remove_dir_all(&worktree.path);
        let _ = self.git(&["branch", "-D", &worktree.branch], &self.repo);
        Ok(())
    }

    pub fn remove_run(&self, run_id: &str) {
        let _ = self.git(&["worktree", "prune"], &self.repo);
        let _ = fs::remove_dir_all(self.root.join(run_id));
    }

    pub fn list(&self, run_id: &str) -> Vec<Worktree> {
        let dir = self.root.join(run_id);
        let Ok(entries) = fs::read_dir(&dir) else {
            return Vec::new();
        };
        let mut worktrees = Vec::new();
        for entry in entries.flatten() {
            let path = entry.path();
            if !path.is_dir() {
                continue;
            }
            let task_id = entry.file_name().to_string_lossy().to_string();
            worktrees.push(Worktree {
                run_id: run_id.to_string(),
                task_id: task_id.clone(),
                branch: format!("aya/{run_id}/{task_id}"),
                path,
            });
        }
        worktrees.sort_by(|left, right| left.task_id.cmp(&right.task_id));
        worktrees
    }

    fn conflict_files(&self) -> Result<Vec<String>, HarnessError> {
        let outcome = self.git(&["diff", "--name-only", "--diff-filter=U"], &self.repo)?;
        Ok(outcome
            .stdout
            .lines()
            .map(str::trim)
            .filter(|line| !line.is_empty())
            .map(str::to_string)
            .collect())
    }

    fn git(&self, args: &[&str], cwd: &Path) -> Result<GitOutput, HarnessError> {
        let mut command = Command::new("git");
        command
            .arg("-c")
            .arg(format!("safe.directory={}", self.repo.display()))
            .arg("-c")
            .arg("core.fileMode=false")
            .arg("-C")
            .arg(cwd)
            .arg("--no-optional-locks")
            .args(args);
        let output = command
            .output()
            .map_err(|error| HarnessError::Execution(format!("git spawn failed: {error}")))?;
        Ok(GitOutput {
            stdout: String::from_utf8_lossy(&output.stdout).to_string(),
            stderr: String::from_utf8_lossy(&output.stderr).to_string(),
            code: output.status.code().unwrap_or(-1),
        })
    }
}

struct GitOutput {
    stdout: String,
    stderr: String,
    code: i32,
}

impl GitOutput {
    fn status_success(&self) -> bool {
        self.code == 0
    }
}

impl std::fmt::Display for GitOutput {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            formatter,
            "{}",
            if self.stderr.trim().is_empty() {
                self.stdout.trim()
            } else {
                self.stderr.trim()
            }
        )
    }
}
