use std::fs;
use std::path::PathBuf;
use std::process::Command;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::error::HarnessError;

#[derive(Debug, Clone)]
pub struct GitPolicy {
    pub allow_write: bool,
    pub allow_destructive: bool,
}

impl Default for GitPolicy {
    fn default() -> Self {
        Self {
            allow_write: false,
            allow_destructive: false,
        }
    }
}

#[derive(Debug, Clone)]
pub struct GitOutcome {
    pub command: String,
    pub stdout: String,
    pub stderr: String,
    pub code: i32,
    pub checkpoint: Option<String>,
}

impl GitOutcome {
    pub fn is_success(&self) -> bool {
        self.code == 0
    }
}

#[derive(Debug, Clone)]
pub enum GitOp {
    Status,
    Diff { staged: bool, path: Option<String> },
    Log { limit: u32, path: Option<String> },
    BranchList,
    Checkout { branch: String, confirm: bool },
    Add { paths: Vec<String> },
    Commit { message: String },
    Apply { patch_path: String },
    Stash { message: String },
    Reset { hard: bool, confirm: bool },
    Discard { path: String },
}

pub struct GitEngine {
    repo: PathBuf,
    policy: GitPolicy,
    checkpoint_dir: PathBuf,
}

impl GitEngine {
    pub fn new(repo: PathBuf, checkpoint_dir: PathBuf, policy: GitPolicy) -> Self {
        Self {
            repo,
            policy,
            checkpoint_dir,
        }
    }

    pub fn policy(&self) -> &GitPolicy {
        &self.policy
    }

    pub fn is_dirty(&self) -> Result<bool, HarnessError> {
        let outcome = self.run_git(&["status", "--porcelain=v1"])?;
        if outcome.code != 0 {
            return Err(HarnessError::Execution(format!(
                "git status failed: {}",
                outcome.stderr.trim()
            )));
        }
        Ok(!outcome.stdout.trim().is_empty())
    }

    pub fn execute(&self, op: GitOp) -> Result<GitOutcome, HarnessError> {
        match op {
            GitOp::Status => self.read(&["status", "--porcelain=v1", "-b"]),
            GitOp::Diff { staged, path } => {
                let mut args = vec!["diff"];
                if staged {
                    args.push("--cached");
                }
                let path = validate_path(path)?;
                if let Some(path) = path.as_deref() {
                    args.extend_from_slice(&["--", path]);
                }
                self.read(&args)
            }
            GitOp::Log { limit, path } => {
                let limit = limit.to_string();
                let mut args = vec!["log", "--oneline", "-n", &limit];
                let path = validate_path(path)?;
                if let Some(path) = path.as_deref() {
                    args.extend_from_slice(&["--", path]);
                }
                self.read(&args)
            }
            GitOp::BranchList => self.read(&["branch", "--list"]),
            GitOp::Checkout { branch, confirm } => {
                self.require_write()?;
                let dirty = self.is_dirty()?;
                if dirty && !confirm {
                    return Err(HarnessError::Permission(
                        "checkout requires confirmation: working tree is dirty".into(),
                    ));
                }
                let checkpoint = if dirty {
                    Some(self.checkpoint("checkout")?)
                } else {
                    None
                };
                let outcome = self.run_git(&["checkout", &branch])?;
                Ok(with_checkpoint(outcome, checkpoint))
            }
            GitOp::Add { paths } => {
                self.require_write()?;
                let mut args: Vec<String> = vec!["add".into()];
                for path in paths {
                    args.push(validate_path(Some(path))?.unwrap_or_default());
                }
                let refs: Vec<&str> = args.iter().map(String::as_str).collect();
                self.read(&refs)
            }
            GitOp::Commit { message } => {
                self.require_write()?;
                if message.trim().is_empty() {
                    return Err(HarnessError::BadRequest(
                        "commit message is required".into(),
                    ));
                }
                self.read(&["commit", "-m", &message])
            }
            GitOp::Apply { patch_path } => {
                self.require_write()?;
                let dirty = self.is_dirty()?;
                if dirty {
                    let checkpoint = self.checkpoint("apply")?;
                    let outcome = self.run_git(&["apply", &patch_path])?;
                    Ok(with_checkpoint(outcome, Some(checkpoint)))
                } else {
                    self.read(&["apply", &patch_path])
                }
            }
            GitOp::Stash { message } => {
                self.require_write()?;
                let dirty = self.is_dirty()?;
                if !dirty {
                    return Err(HarnessError::BadRequest(
                        "nothing to stash: working tree is clean".into(),
                    ));
                }
                self.read(&["stash", "push", "-m", &message])
            }
            GitOp::Reset { hard, confirm } => {
                self.require_write()?;
                if hard && !self.policy.allow_destructive {
                    return Err(HarnessError::Permission(
                        "hard reset requires destructive git permission".into(),
                    ));
                }
                if !confirm {
                    return Err(HarnessError::Permission(
                        "reset requires explicit confirmation".into(),
                    ));
                }
                let checkpoint = self.checkpoint("reset")?;
                let outcome = if hard {
                    self.run_git(&["reset", "--hard", "HEAD"])?
                } else {
                    self.run_git(&["reset", "HEAD"])?
                };
                Ok(with_checkpoint(outcome, Some(checkpoint)))
            }
            GitOp::Discard { path } => {
                self.require_write()?;
                let path = validate_path(Some(path))?.ok_or_else(|| {
                    HarnessError::BadRequest("path is required to reject changes".into())
                })?;
                let checkpoint = self.checkpoint("discard")?;
                let status = self.run_git(&["status", "--porcelain=v1", "--", &path])?;
                let status_line = status.stdout.lines().next().unwrap_or("");
                let outcome = if status_line.starts_with("??") {
                    let target = self.repo.join(&path);
                    if target.is_file() {
                        fs::remove_file(&target).map_err(|e| {
                            HarnessError::Execution(format!("remove untracked {path}: {e}"))
                        })?;
                    } else if target.is_dir() {
                        fs::remove_dir_all(&target).map_err(|e| {
                            HarnessError::Execution(format!("remove untracked dir {path}: {e}"))
                        })?;
                    }
                    GitOutcome {
                        command: format!("rm {path}"),
                        stdout: format!("Removed untracked {path}"),
                        stderr: String::new(),
                        code: 0,
                        checkpoint: Some(checkpoint),
                    }
                } else {
                    let checkout = self.run_git(&["checkout", "HEAD", "--", &path])?;
                    if checkout.is_success() {
                        with_checkpoint(checkout, Some(checkpoint))
                    } else {
                        // Newly staged file not yet in HEAD: unstage and remove.
                        let _ = self.run_git(&["reset", "HEAD", "--", &path])?;
                        let target = self.repo.join(&path);
                        if target.is_file() {
                            let _ = fs::remove_file(&target);
                        }
                        GitOutcome {
                            command: format!("reset+rm {path}"),
                            stdout: format!("Reverted staged new file {path}"),
                            stderr: String::new(),
                            code: 0,
                            checkpoint: Some(checkpoint),
                        }
                    }
                };
                Ok(outcome)
            }
        }
    }

    fn require_write(&self) -> Result<(), HarnessError> {
        if !self.policy.allow_write {
            return Err(HarnessError::Permission(
                "git write operations are disabled by policy".into(),
            ));
        }
        Ok(())
    }

    fn read(&self, args: &[&str]) -> Result<GitOutcome, HarnessError> {
        self.run_git(args)
    }

    fn run_git(&self, args: &[&str]) -> Result<GitOutcome, HarnessError> {
        if !self.repo.exists() {
            return Err(HarnessError::Execution(format!(
                "repository does not exist: {}",
                self.repo.display()
            )));
        }
        let mut command = Command::new("git");
        command
            .arg("-c")
            .arg(format!("safe.directory={}", self.repo.display()))
            .arg("-c")
            .arg("core.fileMode=false")
            .arg("-C")
            .arg(&self.repo)
            .arg("--no-optional-locks")
            .args(args);
        let output = command
            .output()
            .map_err(|error| HarnessError::Execution(format!("git spawn failed: {error}")))?;
        Ok(GitOutcome {
            command: format!("git {}", args.join(" ")),
            stdout: String::from_utf8_lossy(&output.stdout).to_string(),
            stderr: String::from_utf8_lossy(&output.stderr).to_string(),
            code: output.status.code().unwrap_or(-1),
            checkpoint: None,
        })
    }

    fn checkpoint(&self, name: &str) -> Result<String, HarnessError> {
        fs::create_dir_all(&self.checkpoint_dir).map_err(|error| {
            HarnessError::Internal(format!(
                "create checkpoint dir {}: {error}",
                self.checkpoint_dir.display()
            ))
        })?;
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|duration| duration.as_secs())
            .unwrap_or(0);
        let path = self
            .checkpoint_dir
            .join(format!("checkpoint-{stamp}-{name}.patch"));
        let outcome = self.run_git(&["diff", "HEAD"])?;
        if !outcome.is_success() {
            return Err(HarnessError::Execution("checkpoint diff failed".into()));
        }
        fs::write(&path, &outcome.stdout).map_err(|error| {
            HarnessError::Internal(format!("write checkpoint {}: {error}", path.display()))
        })?;
        Ok(path.display().to_string())
    }
}

fn with_checkpoint(outcome: GitOutcome, checkpoint: Option<String>) -> GitOutcome {
    GitOutcome {
        command: outcome.command,
        stdout: outcome.stdout,
        stderr: outcome.stderr,
        code: outcome.code,
        checkpoint,
    }
}

fn validate_path(path: Option<String>) -> Result<Option<String>, HarnessError> {
    let Some(path) = path else {
        return Ok(None);
    };
    let path = path.trim().to_string();
    if path.is_empty() {
        return Ok(None);
    }
    if path.starts_with('/') || path.contains("..") {
        return Err(HarnessError::BadRequest(
            "git path must stay inside the repository".into(),
        ));
    }
    Ok(Some(path))
}
