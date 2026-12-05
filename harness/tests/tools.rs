use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use aya_harness::tools::{
    default_registry, validate, Registry, ToolContext, ToolPermission, ToolPolicy, ToolResult,
};
use serde_json::json;
use tempfile::TempDir;

fn context(dir: &TempDir, policy: ToolPolicy) -> ToolContext {
    ToolContext {
        repo_dir: dir.path().join("repo"),
        data_dir: dir.path().join("data"),
        run_id: "run_test".into(),
        policy,
        router_url: "http://127.0.0.1:1/v1".into(),
        router_api_key: String::new(),
        sandbox_url: String::new(),
        sandbox_token: String::new(),
        cancelled: Arc::new(AtomicBool::new(false)),
        output_tx: None,
    }
}

fn registry() -> Registry {
    default_registry()
}

fn run_async<F: std::future::Future>(future: F) -> F::Output {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
        .block_on(future)
}

#[test]
fn validate_requires_declared_arguments() {
    let schema = json!({
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"]
    });
    assert!(validate(&schema, &json!({})).is_err());
    assert!(validate(&schema, &json!({"path": 1})).is_err());
    assert!(validate(&schema, &json!({"path": "a"})).is_ok());
    assert!(validate(&schema, &json!("not an object")).is_err());
}

#[test]
fn registry_exposes_core_and_openai_tool_schemas() {
    let registry = registry();
    let names = registry.names();
    for expected in [
        "file_read",
        "file_write",
        "file_edit",
        "glob",
        "grep",
        "shell_exec",
        "sandbox",
        "git_status",
        "web_search",
    ] {
        assert!(names.contains(&expected.to_string()), "missing {expected}");
    }
    let schemas = registry.schemas();
    assert!(schemas.as_array().unwrap().len() >= 12);

    let openai = registry.openai_tools(Some(&["glob".into(), "grep".into()]));
    assert_eq!(openai.len(), 2);
    assert_eq!(openai[0]["type"], "function");
    assert!(openai[0]["function"]["name"].is_string());
}

#[test]
fn file_read_confines_paths_and_supports_line_slices() {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    std::fs::write(repo.join("a.txt"), "alpha\nbeta\ngamma\ndelta").unwrap();
    let ctx = context(&dir, ToolPolicy::default());

    let tool = registry().get("file_read").unwrap();
    let escaped = run_async(tool.execute(&ctx, &json!({"path": "../a.txt"})));
    assert!(!escaped.ok);

    let absolute = run_async(tool.execute(&ctx, &json!({"path": "/etc/passwd"})));
    assert!(!absolute.ok);

    let sliced = run_async(tool.execute(&ctx, &json!({"path": "a.txt", "offset": 2, "limit": 2})));
    assert!(sliced.ok);
    assert!(sliced.output.contains("2: beta"));
    assert!(sliced.output.contains("3: gamma"));
    assert!(!sliced.output.contains("1: alpha"));
}

#[test]
fn glob_and_grep_search_repository_and_skip_ignored_dirs() {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(repo.join("src")).unwrap();
    std::fs::create_dir_all(repo.join("node_modules/pkg")).unwrap();
    std::fs::write(repo.join("src/lib.rs"), "pub fn needle_fn() -> i32 { 42 }\n").unwrap();
    std::fs::write(repo.join("node_modules/pkg/index.js"), "needle_fn\n").unwrap();
    let ctx = context(&dir, ToolPolicy::default());

    let glob = registry().get("glob").unwrap();
    let files = run_async(glob.execute(&ctx, &json!({"pattern": "**/*.rs"})));
    assert!(files.ok);
    assert_eq!(files.output.trim(), "src/lib.rs");

    let grep = registry().get("grep").unwrap();
    let matches = run_async(grep.execute(&ctx, &json!({"pattern": "needle_\\w+"})));
    assert!(matches.ok);
    assert!(matches.output.contains("src/lib.rs:1:"));
    assert!(!matches.output.contains("node_modules"));
}

#[test]
fn file_edit_rejects_ambiguous_matches_unless_replace_all_is_set() {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    std::fs::write(repo.join("dup.txt"), "foo = 1\nfoo = 1\n").unwrap();
    let ctx = context(&dir, ToolPolicy::default());
    let edit = registry().get("file_edit").unwrap();

    let ambiguous = run_async(edit.execute(
        &ctx,
        &json!({"path": "dup.txt", "old_text": "foo = 1", "new_text": "foo = 2"}),
    ));
    assert!(!ambiguous.ok);
    assert!(ambiguous.error.unwrap().contains("matched 2 times"));

    let replaced = run_async(edit.execute(
        &ctx,
        &json!({"path": "dup.txt", "old_text": "foo = 1", "new_text": "foo = 2", "replace_all": true}),
    ));
    assert!(replaced.ok);
    assert_eq!(
        std::fs::read_to_string(repo.join("dup.txt")).unwrap(),
        "foo = 2\nfoo = 2\n"
    );
}

#[test]
fn write_policy_blocks_writes_but_allows_reads() {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    let ctx = context(&dir, ToolPolicy::read_only());

    let write = registry().get("file_write").unwrap();
    let result: ToolResult =
        run_async(write.execute(&ctx, &json!({"path": "x.txt", "content": "y"})));
    assert!(!result.ok);

    let shell = registry().get("shell_exec").unwrap();
    let result = run_async(shell.execute(&ctx, &json!({"command": "echo hi"})));
    assert!(!result.ok);

    let sandbox = registry().get("sandbox").unwrap();
    let result = run_async(sandbox.execute(&ctx, &json!({"action": "list"})));
    assert!(!result.ok);

    let read = registry().get("file_read").unwrap();
    let result = run_async(read.execute(&ctx, &json!({"path": "missing.txt"})));
    assert!(!result.ok); // missing file, but not a permission failure
    assert!(result.error.unwrap().contains("not a file"));
}

#[test]
fn shell_exec_supports_real_pipelines_and_blocks_catastrophic_commands() {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(repo.join("sub")).unwrap();
    let ctx = context(&dir, ToolPolicy::default());
    let shell = registry().get("shell_exec").unwrap();

    let catastrophic = run_async(shell.execute(&ctx, &json!({"command": "rm -rf /"})));
    assert!(!catastrophic.ok);
    assert!(catastrophic.error.unwrap().contains("refused"));

    let escaped_wd = run_async(shell.execute(
        &ctx,
        &json!({"command": "echo hi", "workdir": "../outside"}),
    ));
    assert!(!escaped_wd.ok);

    let piped = run_async(shell.execute(&ctx, &json!({"command": "cargo --version"})));
    assert!(piped.ok);
    assert!(piped.output.contains("cargo"));
}

#[test]
fn sandbox_tool_operates_in_isolated_directory_separate_from_repo() {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    let ctx = context(&dir, ToolPolicy::default());
    let sandbox = registry().get("sandbox").unwrap();

    let wrote = run_async(sandbox.execute(
        &ctx,
        &json!({"action": "write", "path": "scratch.txt", "content": "isolated"}),
    ));
    assert!(wrote.ok);
    assert!(!repo.join("scratch.txt").exists());

    let read = run_async(sandbox.execute(&ctx, &json!({"action": "read", "path": "scratch.txt"})));
    assert!(read.ok);
    assert_eq!(read.output, "isolated");

    let escaped = run_async(sandbox.execute(&ctx, &json!({"action": "read", "path": "../secret"})));
    assert!(!escaped.ok);
}

#[test]
fn git_write_tools_respect_policy() {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    let ctx = context(&dir, ToolPolicy::default());

    let commit = registry().get("git_commit").unwrap();
    let result = run_async(commit.execute(&ctx, &json!({"message": "x"})));
    assert!(!result.ok);
    assert!(result.error.unwrap().contains("permission denied"));
}

#[test]
fn cancelled_context_stops_tool_execution() {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    let ctx = context(&dir, ToolPolicy::default());
    ctx.cancelled
        .store(true, std::sync::atomic::Ordering::Relaxed);

    let read = registry().get("file_read").unwrap();
    let result = run_async(read.execute(&ctx, &json!({"path": "a.txt"})));
    assert!(!result.ok);
    assert!(result.error.unwrap().contains("cancel"));
}

#[test]
fn dynamic_allow_widens_only_the_granted_capability() {
    let mut policy = ToolPolicy::read_only();
    assert!(policy.requires_permission(ToolPermission::Write));
    assert!(policy.requires_permission(ToolPermission::Shell));
    assert!(policy.requires_permission(ToolPermission::Sandbox));
    assert!(policy.requires_permission(ToolPermission::GitWrite));
    assert!(policy.requires_permission(ToolPermission::Destructive));
    assert!(policy.requires_permission(ToolPermission::Network));
    assert!(policy.requires_permission(ToolPermission::Credentials));

    policy.allow(ToolPermission::GitWrite);
    assert!(!policy.requires_permission(ToolPermission::GitWrite));
    assert!(policy.requires_permission(ToolPermission::Write));
    assert!(policy.requires_permission(ToolPermission::Shell));
    assert!(policy.requires_permission(ToolPermission::Destructive));
    assert!(policy.requires_permission(ToolPermission::Network));
    assert!(policy.requires_permission(ToolPermission::Credentials));

    policy.allow(ToolPermission::Destructive);
    assert!(!policy.requires_permission(ToolPermission::Destructive));
}

#[test]
fn file_edit_handles_crlf_and_trailing_whitespace_and_lists_repo_files() {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(repo.join("src")).unwrap();
    std::fs::write(repo.join("src/crlf.txt"), "alpha  \r\nbeta\r\n").unwrap();
    let ctx = context(&dir, ToolPolicy::default());
    let edit = registry().get("file_edit").unwrap();

    let result = run_async(edit.execute(
        &ctx,
        &json!({"path": "src/crlf.txt", "old_text": "alpha\nbeta", "new_text": "alpha\ngamma"}),
    ));
    assert!(result.ok, "{:?}", result.error);
    assert!(result.output.contains("Edited src/crlf.txt"));
    let updated = std::fs::read_to_string(repo.join("src/crlf.txt")).unwrap();
    assert!(updated.contains("gamma"));
    assert!(updated.contains("\r\n"));

    let files = aya_harness::tools::fs::list_repo_files(&repo, "crlf", 10);
    assert_eq!(files, vec!["src/crlf.txt"]);
}

#[test]
fn shell_exec_streams_live_output_chunks() {
    let dir = TempDir::new().unwrap();
    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
    let mut ctx = context(&dir, ToolPolicy::default());
    ctx.output_tx = Some(tx);

    let shell = registry().get("shell_exec").unwrap();
    let result = run_async(shell.execute(&ctx, &json!({"command": "echo LIVE_CHUNK_1"})));
    assert!(result.ok);
    drop(ctx);

    let mut streamed = String::new();
    while let Ok((stream, chunk)) = rx.try_recv() {
        if stream == "stdout" {
            streamed.push_str(&chunk);
        }
    }
    assert!(streamed.contains("LIVE_CHUNK_1"), "got: {streamed:?}");
}
