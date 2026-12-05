use std::fs;
use std::path::{Component, Path, PathBuf};
use std::time::Instant;

use globset::GlobBuilder;
use regex::RegexBuilder;
use serde_json::json;
use tokio::task;

use super::{validate, Tool, ToolContext, ToolPermission, ToolResult};

const MAX_READ_CHARS: usize = 1_000_000;
const MAX_ENTRIES: usize = 500;
const SKIP_DIRS: &[&str] = &[
    ".git",
    "target",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".idea",
];

fn resolve(ctx: &ToolContext, rel: &str) -> Result<PathBuf, String> {
    let rel = rel.trim();
    if rel.is_empty() {
        return Err("path is required".into());
    }
    let path = Path::new(rel);
    if path.is_absolute() {
        return Err("path must be relative to the repository".into());
    }
    if path
        .components()
        .any(|component| matches!(component, Component::ParentDir))
    {
        return Err("path must not contain '..'".into());
    }
    let repo = ctx
        .repo_dir
        .canonicalize()
        .unwrap_or_else(|_| ctx.repo_dir.clone());
    let target = repo.join(path);
    if !target.starts_with(&repo) {
        return Err("path escapes the repository".into());
    }
    Ok(target)
}

fn resolve_optional_root(ctx: &ToolContext, rel: Option<&str>) -> Result<(PathBuf, PathBuf), String> {
    let repo = ctx
        .repo_dir
        .canonicalize()
        .unwrap_or_else(|_| ctx.repo_dir.clone());
    let trimmed = rel.map(str::trim).filter(|s| !s.is_empty() && *s != ".");
    let target = match trimmed {
        Some(path_str) => resolve(ctx, path_str)?,
        None => repo.clone(),
    };
    Ok((repo, target))
}

fn require_allowed(ctx: &ToolContext, permission: ToolPermission) -> Result<(), ToolResult> {
    ctx.cancel_check()
        .map_err(|error| ToolResult::fail(error.to_string()))?;
    if !ctx.policy.permits(permission) {
        return Err(ToolResult::fail(format!(
            "permission denied: {permission:?} is disabled by policy"
        )));
    }
    Ok(())
}

fn args_str(args: &serde_json::Value, key: &str) -> String {
    args[key].as_str().unwrap_or("").trim().to_string()
}

fn is_ignored_dir(name: &str) -> bool {
    SKIP_DIRS.contains(&name)
}

pub struct FileRead;

#[async_trait::async_trait]
impl Tool for FileRead {
    fn name(&self) -> &str {
        "file_read"
    }

    fn description(&self) -> &str {
        "Read a UTF-8 file inside the repository. Supports optional 1-based offset, line limit, and numbered lines."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path in repository"},
                "offset": {"type": "integer", "description": "1-based line number to start from"},
                "limit": {"type": "integer", "description": "Maximum number of lines to return"},
                "line_numbers": {"type": "boolean", "description": "Prefix each line with its 1-based line number"}
            },
            "required": ["path"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = require_allowed(ctx, ToolPermission::Read) {
            return error.with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let target = match resolve(ctx, &args_str(args, "path")) {
            Ok(target) => target,
            Err(error) => return ToolResult::fail(error).with_duration(started),
        };
        let offset = args["offset"].as_u64().map(|v| v.max(1) as usize);
        let limit = args["limit"].as_u64().map(|v| v.clamp(1, 5000) as usize);
        let line_numbers = args["line_numbers"].as_bool().unwrap_or(false)
            || offset.is_some()
            || limit.is_some();

        let result = task::spawn_blocking(move || {
            if !target.is_file() {
                return ToolResult::fail("not a file");
            }
            let bytes = match fs::read(&target) {
                Ok(bytes) => bytes,
                Err(error) => return ToolResult::fail(format!("read failed: {error}")),
            };
            if bytes.is_empty() {
                return ToolResult::ok("[empty file]");
            }
            if bytes.iter().take(8192).any(|b| *b == 0) {
                return ToolResult::fail(format!("binary file ({} bytes)", bytes.len()));
            }
            let content = String::from_utf8_lossy(&bytes).into_owned();
            if !line_numbers {
                let content: String = content.chars().take(MAX_READ_CHARS).collect();
                return ToolResult::ok(content);
            }
            let all_lines: Vec<&str> = content.lines().collect();
            let total = all_lines.len();
            let start = offset.unwrap_or(1).saturating_sub(1).min(total);
            let max_lines = limit.unwrap_or(2000);
            let end = (start + max_lines).min(total);
            let mut out = String::new();
            for (idx, line) in all_lines[start..end].iter().enumerate() {
                out.push_str(&format!("{}: {}\n", start + idx + 1, line));
                if out.len() >= MAX_READ_CHARS {
                    break;
                }
            }
            if end < total {
                out.push_str(&format!(
                    "\n[Showing lines {}-{} of {}. Use offset={} to read more.]",
                    start + 1,
                    end,
                    total,
                    end + 1
                ));
            }
            ToolResult::ok(out.trim_end().to_string())
        })
        .await
        .unwrap_or_else(|error| ToolResult::fail(format!("read task failed: {error}")));
        result.with_duration(started)
    }
}

pub struct FileList;

#[async_trait::async_trait]
impl Tool for FileList {
    fn name(&self) -> &str {
        "file_list"
    }

    fn description(&self) -> &str {
        "List directory entries inside the repository (names only)."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = require_allowed(ctx, ToolPermission::Read) {
            return error.with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let target = match resolve(ctx, &args_str(args, "path")) {
            Ok(target) => target,
            Err(error) => return ToolResult::fail(error).with_duration(started),
        };
        let result = task::spawn_blocking(move || {
            if !target.is_dir() {
                return ToolResult::fail("not a directory");
            }
            let mut names: Vec<String> = match fs::read_dir(&target) {
                Ok(entries) => entries
                    .filter_map(|entry| entry.ok())
                    .map(|entry| entry.file_name().to_string_lossy().to_string())
                    .take(MAX_ENTRIES)
                    .collect(),
                Err(error) => return ToolResult::fail(format!("list failed: {error}")),
            };
            names.sort();
            ToolResult::ok(names.join("\n"))
        })
        .await
        .unwrap_or_else(|error| ToolResult::fail(format!("list task failed: {error}")));
        result.with_duration(started)
    }
}

pub struct FileSearch;

#[async_trait::async_trait]
impl Tool for FileSearch {
    fn name(&self) -> &str {
        "file_search"
    }

    fn description(&self) -> &str {
        "Search file paths and small text files inside the repository for a substring."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "pattern": {"type": "string"},
                "max_results": {"type": "integer"}
            },
            "required": ["path", "pattern"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = require_allowed(ctx, ToolPermission::Read) {
            return error.with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let root = match resolve(ctx, &args_str(args, "path")) {
            Ok(root) => root,
            Err(error) => return ToolResult::fail(error).with_duration(started),
        };
        let pattern = args_str(args, "pattern").to_lowercase();
        let max_results = args["max_results"].as_u64().unwrap_or(50) as usize;
        let result = task::spawn_blocking(move || search_recursive(&root, &pattern, max_results))
            .await
            .unwrap_or_else(|error| ToolResult::fail(format!("search task failed: {error}")));
        result.with_duration(started)
    }
}

fn search_recursive(root: &Path, pattern: &str, max_results: usize) -> ToolResult {
    let mut matches: Vec<String> = Vec::new();
    let mut stack = vec![root.to_path_buf()];
    let mut visited = 0usize;
    while let Some(dir) = stack.pop() {
        if matches.len() >= max_results || visited > 10_000 {
            break;
        }
        visited += 1;
        let entries = match fs::read_dir(&dir) {
            Ok(entries) => entries,
            Err(_) => continue,
        };
        for entry in entries.flatten() {
            if matches.len() >= max_results {
                break;
            }
            let path = entry.path();
            let raw_name = entry.file_name().to_string_lossy().to_string();
            let name = raw_name.to_lowercase();
            if name.contains(pattern) {
                matches.push(path.display().to_string());
                continue;
            }
            if path.is_dir() {
                if !name.starts_with('.') && !is_ignored_dir(&raw_name) {
                    stack.push(path);
                }
            } else if let Ok(metadata) = entry.metadata() {
                if metadata.len() <= 256_000 {
                    if let Ok(content) = fs::read_to_string(&path) {
                        if content.to_lowercase().contains(pattern) {
                            matches.push(path.display().to_string());
                        }
                    }
                }
            }
        }
    }
    if matches.is_empty() {
        ToolResult::ok("no matches")
    } else {
        ToolResult::ok(matches.join("\n"))
    }
}

pub struct GlobFiles;

#[async_trait::async_trait]
impl Tool for GlobFiles {
    fn name(&self) -> &str {
        "glob"
    }

    fn description(&self) -> &str {
        "Find files in the repository matching a glob pattern (e.g. '**/*.rs', 'src/**/*.tsx'). Automatically skips .git, target, node_modules, .venv."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern (e.g. '**/*.rs')"},
                "path": {"type": "string", "description": "Optional starting directory (default '.')"},
                "limit": {"type": "integer", "description": "Maximum files to return (default 200)"}
            },
            "required": ["pattern"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = require_allowed(ctx, ToolPermission::Read) {
            return error.with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let pattern = args_str(args, "pattern");
        if pattern.is_empty() {
            return ToolResult::fail("pattern is required").with_duration(started);
        }
        let glob = match GlobBuilder::new(&pattern)
            .literal_separator(false)
            .build()
        {
            Ok(g) => g.compile_matcher(),
            Err(error) => return ToolResult::fail(format!("invalid glob pattern: {error}")).with_duration(started),
        };
        let (repo, root) = match resolve_optional_root(ctx, args["path"].as_str()) {
            Ok(pair) => pair,
            Err(error) => return ToolResult::fail(error).with_duration(started),
        };
        let limit = args["limit"].as_u64().unwrap_or(200).clamp(1, 1000) as usize;

        let result = task::spawn_blocking(move || {
            let mut found = Vec::new();
            let mut stack = vec![root];
            while let Some(dir) = stack.pop() {
                if found.len() >= limit {
                    break;
                }
                let Ok(entries) = fs::read_dir(&dir) else {
                    continue;
                };
                for entry in entries.flatten() {
                    let path = entry.path();
                    let name = entry.file_name().to_string_lossy().to_string();
                    if path.is_dir() {
                        if !is_ignored_dir(&name) {
                            stack.push(path);
                        }
                        continue;
                    }
                    let rel = path
                        .strip_prefix(&repo)
                        .unwrap_or(&path)
                        .to_string_lossy()
                        .replace('\\', "/");
                    if glob.is_match(&rel) || glob.is_match(&name) {
                        found.push(rel);
                        if found.len() >= limit {
                            break;
                        }
                    }
                }
            }
            found.sort();
            if found.is_empty() {
                ToolResult::ok("no files matched")
            } else {
                ToolResult::ok(found.join("\n"))
            }
        })
        .await
        .unwrap_or_else(|error| ToolResult::fail(format!("glob task failed: {error}")));
        result.with_duration(started)
    }
}

pub struct GrepTool;

#[async_trait::async_trait]
impl Tool for GrepTool {
    fn name(&self) -> &str {
        "grep"
    }

    fn description(&self) -> &str {
        "Search file contents in the repository with regex or literal matching. Returns 'file:line: preview'."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regex or literal text to search"},
                "path": {"type": "string", "description": "Optional directory or file to search (default '.')"},
                "include": {"type": "string", "description": "Optional filename glob filter (e.g. '*.rs')"},
                "literal": {"type": "boolean", "description": "Treat pattern as literal text instead of regex"},
                "case_sensitive": {"type": "boolean", "description": "Case-sensitive match (default true)"},
                "limit": {"type": "integer", "description": "Maximum matches to return (default 100)"}
            },
            "required": ["pattern"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = require_allowed(ctx, ToolPermission::Read) {
            return error.with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let raw_pattern = args["pattern"].as_str().unwrap_or("").to_string();
        if raw_pattern.is_empty() {
            return ToolResult::fail("pattern is required").with_duration(started);
        }
        let literal = args["literal"].as_bool().unwrap_or(false);
        let case_sensitive = args["case_sensitive"].as_bool().unwrap_or(true);
        let expr = if literal {
            regex::escape(&raw_pattern)
        } else {
            raw_pattern
        };
        let re = match RegexBuilder::new(&expr)
            .case_insensitive(!case_sensitive)
            .build()
        {
            Ok(re) => re,
            Err(error) => return ToolResult::fail(format!("invalid regex: {error}")).with_duration(started),
        };

        let include_matcher = match args["include"].as_str().map(str::trim).filter(|s| !s.is_empty()) {
            Some(glob_str) => match GlobBuilder::new(glob_str).build() {
                Ok(g) => Some(g.compile_matcher()),
                Err(error) => return ToolResult::fail(format!("invalid include glob: {error}")).with_duration(started),
            },
            None => None,
        };

        let (repo, root) = match resolve_optional_root(ctx, args["path"].as_str()) {
            Ok(pair) => pair,
            Err(error) => return ToolResult::fail(error).with_duration(started),
        };
        let limit = args["limit"].as_u64().unwrap_or(100).clamp(1, 500) as usize;

        let result = task::spawn_blocking(move || {
            let mut hits = Vec::new();
            let mut files = Vec::new();
            if root.is_file() {
                files.push(root);
            } else {
                let mut stack = vec![root];
                while let Some(dir) = stack.pop() {
                    let Ok(entries) = fs::read_dir(&dir) else {
                        continue;
                    };
                    for entry in entries.flatten() {
                        let path = entry.path();
                        let name = entry.file_name().to_string_lossy().to_string();
                        if path.is_dir() {
                            if !is_ignored_dir(&name) {
                                stack.push(path);
                            }
                            continue;
                        }
                        if let Some(matcher) = &include_matcher {
                            let rel = path
                                .strip_prefix(&repo)
                                .unwrap_or(&path)
                                .to_string_lossy()
                                .replace('\\', "/");
                            if !matcher.is_match(&name) && !matcher.is_match(&rel) {
                                continue;
                            }
                        }
                        files.push(path);
                    }
                }
            }
            files.sort();

            for file in files {
                if hits.len() >= limit {
                    break;
                }
                let Ok(meta) = fs::metadata(&file) else {
                    continue;
                };
                if meta.len() > 1_000_000 {
                    continue;
                }
                let Ok(text) = fs::read_to_string(&file) else {
                    continue;
                };
                let rel = file
                    .strip_prefix(&repo)
                    .unwrap_or(&file)
                    .to_string_lossy()
                    .replace('\\', "/");
                for (idx, line) in text.lines().enumerate() {
                    if re.is_match(line) {
                        let preview: String = line.trim().chars().take(240).collect();
                        hits.push(format!("{rel}:{}: {preview}", idx + 1));
                        if hits.len() >= limit {
                            break;
                        }
                    }
                }
            }

            if hits.is_empty() {
                ToolResult::ok("no matches")
            } else {
                ToolResult::ok(hits.join("\n"))
            }
        })
        .await
        .unwrap_or_else(|error| ToolResult::fail(format!("grep task failed: {error}")));
        result.with_duration(started)
    }
}

pub struct FileWrite;

#[async_trait::async_trait]
impl Tool for FileWrite {
    fn name(&self) -> &str {
        "file_write"
    }

    fn description(&self) -> &str {
        "Create or overwrite a UTF-8 file inside the repository."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"}
            },
            "required": ["path", "content"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Write
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = require_allowed(ctx, ToolPermission::Write) {
            return error.with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let target = match resolve(ctx, &args_str(args, "path")) {
            Ok(target) => target,
            Err(error) => return ToolResult::fail(error).with_duration(started),
        };
        let content = args["content"].as_str().unwrap_or("").to_string();
        let result = task::spawn_blocking(move || {
            if let Some(parent) = target.parent() {
                if let Err(error) = fs::create_dir_all(parent) {
                    return ToolResult::fail(format!("create dirs failed: {error}"));
                }
            }
            let bytes = content.len();
            match fs::write(&target, content) {
                Ok(()) => ToolResult::ok(format!("wrote {bytes} bytes")),
                Err(error) => ToolResult::fail(format!("write failed: {error}")),
            }
        })
        .await
        .unwrap_or_else(|error| ToolResult::fail(format!("write task failed: {error}")));
        result.with_duration(started)
    }
}

pub struct FileEdit;

#[async_trait::async_trait]
impl Tool for FileEdit {
    fn name(&self) -> &str {
        "file_edit"
    }

    fn description(&self) -> &str {
        "Replace exact text in a repository file. By default old_text must match uniquely unless replace_all is true."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "replace_all": {"type": "boolean", "description": "Replace every occurrence instead of requiring a unique match"}
            },
            "required": ["path", "old_text", "new_text"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Write
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = require_allowed(ctx, ToolPermission::Write) {
            return error.with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let rel_path = args_str(args, "path");
        let target = match resolve(ctx, &rel_path) {
            Ok(target) => target,
            Err(error) => return ToolResult::fail(error).with_duration(started),
        };
        let old_text = args["old_text"].as_str().unwrap_or("").to_string();
        let new_text = args["new_text"].as_str().unwrap_or("").to_string();
        let replace_all = args["replace_all"].as_bool().unwrap_or(false);
        if old_text.is_empty() {
            return ToolResult::fail("old_text must not be empty").with_duration(started);
        }
        if old_text == new_text {
            return ToolResult::fail("new_text must differ from old_text").with_duration(started);
        }
        let result = task::spawn_blocking(move || {
            let content = match fs::read_to_string(&target) {
                Ok(content) => content,
                Err(error) => return ToolResult::fail(format!("read failed: {error}")),
            };
            let exact_count = content.matches(&old_text).count();
            let (updated, count) = if exact_count > 0 {
                if exact_count > 1 && !replace_all {
                    return ToolResult::fail(format!(
                        "old_text matched {exact_count} times; provide more surrounding context or pass replace_all=true"
                    ));
                }
                let updated = if replace_all {
                    content.replace(&old_text, &new_text)
                } else {
                    content.replacen(&old_text, &new_text, 1)
                };
                (updated, exact_count)
            } else {
                // Fallback 1: CRLF-normalized exact match (preserving file line ending style).
                let file_crlf = content.contains("\r\n");
                let norm_content = content.replace("\r\n", "\n");
                let norm_old = old_text.replace("\r\n", "\n");
                let norm_new = new_text.replace("\r\n", "\n");
                let norm_count = norm_content.matches(&norm_old).count();
                if norm_count > 0 {
                    if norm_count > 1 && !replace_all {
                        return ToolResult::fail(format!(
                            "old_text matched {norm_count} times; provide more surrounding context or pass replace_all=true"
                        ));
                    }
                    let mut next = if replace_all {
                        norm_content.replace(&norm_old, &norm_new)
                    } else {
                        norm_content.replacen(&norm_old, &norm_new, 1)
                    };
                    if file_crlf {
                        next = next.replace('\n', "\r\n");
                    }
                    (next, norm_count)
                } else {
                    // Fallback 2: line-by-line trailing-whitespace-tolerant match.
                    match fuzzy_line_replace(&content, &old_text, &new_text, replace_all) {
                        Ok(pair) => pair,
                        Err(msg) => return ToolResult::fail(msg),
                    }
                }
            };
            match fs::write(&target, &updated) {
                Ok(()) => ToolResult::ok(format_edit_summary(&rel_path, count, &old_text, &new_text)),
                Err(error) => ToolResult::fail(format!("write failed: {error}")),
            }
        })
        .await
        .unwrap_or_else(|error| ToolResult::fail(format!("edit task failed: {error}")));
        result.with_duration(started)
    }
}

pub struct FileDelete;

#[async_trait::async_trait]
impl Tool for FileDelete {
    fn name(&self) -> &str {
        "file_delete"
    }

    fn description(&self) -> &str {
        "Delete a single file inside the repository. Directories are refused."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Write
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = require_allowed(ctx, ToolPermission::Write) {
            return error.with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let target = match resolve(ctx, &args_str(args, "path")) {
            Ok(target) => target,
            Err(error) => return ToolResult::fail(error).with_duration(started),
        };
        let result = task::spawn_blocking(move || {
            if !target.is_file() {
                return ToolResult::fail("not a file");
            }
            match fs::remove_file(&target) {
                Ok(()) => ToolResult::ok("file deleted"),
                Err(error) => ToolResult::fail(format!("delete failed: {error}")),
            }
        })
        .await
        .unwrap_or_else(|error| ToolResult::fail(format!("delete task failed: {error}")));
        result.with_duration(started)
    }
}

fn fuzzy_line_replace(
    content: &str,
    old_text: &str,
    new_text: &str,
    replace_all: bool,
) -> Result<(String, usize), String> {
    let eol = if content.contains("\r\n") { "\r\n" } else { "\n" };
    let trailing_eol = content.ends_with('\n');
    let src_lines: Vec<&str> = content.lines().collect();
    let old_lines: Vec<&str> = old_text.lines().collect();
    if old_lines.is_empty() || old_lines.len() > src_lines.len() {
        return Err("old_text not found in file".into());
    }
    let mut matches = Vec::new();
    for i in 0..=src_lines.len() - old_lines.len() {
        let matched = src_lines[i..i + old_lines.len()]
            .iter()
            .zip(old_lines.iter())
            .all(|(a, b)| a.trim_end() == b.trim_end());
        if matched {
            matches.push(i);
        }
    }
    if matches.is_empty() {
        return Err("old_text not found in file".into());
    }
    if matches.len() > 1 && !replace_all {
        return Err(format!(
            "old_text matched {} times; provide more surrounding context or pass replace_all=true",
            matches.len()
        ));
    }
    let new_lines: Vec<&str> = new_text.lines().collect();
    let mut out: Vec<String> = Vec::with_capacity(src_lines.len());
    let mut idx = 0;
    let mut count = 0;
    while idx < src_lines.len() {
        if matches.contains(&idx) && (replace_all || count == 0) {
            out.extend(new_lines.iter().map(|l| (*l).to_string()));
            idx += old_lines.len();
            count += 1;
        } else {
            out.push(src_lines[idx].to_string());
            idx += 1;
        }
    }
    let mut joined = out.join(eol);
    if trailing_eol {
        joined.push_str(eol);
    }
    Ok((joined, count))
}

fn format_edit_summary(path: &str, count: usize, old_text: &str, new_text: &str) -> String {
    let old_lines: Vec<&str> = old_text.lines().collect();
    let new_lines: Vec<&str> = new_text.lines().collect();
    let mut out = format!(
        "Edited {path} ({count} replacement(s), -{} +{} lines)\n",
        old_lines.len(),
        new_lines.len()
    );
    for line in old_lines.iter().take(20) {
        out.push_str(&format!("- {line}\n"));
    }
    if old_lines.len() > 20 {
        out.push_str(&format!("- ... ({} more removed lines)\n", old_lines.len() - 20));
    }
    for line in new_lines.iter().take(20) {
        out.push_str(&format!("+ {line}\n"));
    }
    if new_lines.len() > 20 {
        out.push_str(&format!("+ ... ({} more added lines)\n", new_lines.len() - 20));
    }
    out.trim_end().to_string()
}

/// Fast repository file index for `@file` autocomplete in the Web UI.
/// Uses `git ls-files` when available and caches the repository file list for
/// 15 seconds so typing `@query` in Docker bind mounts responds in <1ms.
pub fn list_repo_files(repo_dir: &Path, query: &str, limit: usize) -> Vec<String> {
    use std::collections::HashMap;
    use std::sync::{Mutex, OnceLock};
    use std::time::{Duration, Instant};

    static CACHE: OnceLock<Mutex<HashMap<PathBuf, (Instant, Vec<String>)>>> = OnceLock::new();

    let repo = repo_dir
        .canonicalize()
        .unwrap_or_else(|_| repo_dir.to_path_buf());
    let all_files = {
        let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
        let guard = cache.lock().unwrap();
        if let Some((at, list)) = guard.get(&repo) {
            if at.elapsed() < Duration::from_secs(15) {
                Some(list.clone())
            } else {
                None
            }
        } else {
            None
        }
    };

    let all_files = match all_files {
        Some(list) => list,
        None => {
            let collected = collect_repo_files(&repo);
            let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
            let mut guard = cache.lock().unwrap();
            guard.insert(repo.clone(), (Instant::now(), collected.clone()));
            collected
        }
    };

    let needle = query.trim().to_ascii_lowercase();
    let max_items = limit.clamp(1, 200);
    let mut files: Vec<String> = all_files
        .into_iter()
        .filter(|rel| needle.is_empty() || rel.to_ascii_lowercase().contains(&needle))
        .collect();
    files.sort_by(|a, b| {
        let a_base = a.rsplit('/').next().unwrap_or(a).to_ascii_lowercase();
        let b_base = b.rsplit('/').next().unwrap_or(b).to_ascii_lowercase();
        let a_starts = !needle.is_empty() && a_base.starts_with(&needle);
        let b_starts = !needle.is_empty() && b_base.starts_with(&needle);
        b_starts
            .cmp(&a_starts)
            .then_with(|| a.len().cmp(&b.len()))
            .then_with(|| a.cmp(b))
    });
    files.truncate(max_items);
    files
}

fn collect_repo_files(repo: &Path) -> Vec<String> {
    if repo.join(".git").exists() {
        if let Ok(output) = std::process::Command::new("git")
            .args([
                "-c",
                "safe.directory=*",
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
            ])
            .current_dir(repo)
            .output()
        {
            if output.status.success() {
                let text = String::from_utf8_lossy(&output.stdout);
                let files: Vec<String> = text
                    .lines()
                    .map(str::trim)
                    .filter(|l| !l.is_empty())
                    .map(|l| l.replace('\\', "/"))
                    .collect();
                if !files.is_empty() {
                    return files;
                }
            }
        }
    }
    let mut files = Vec::new();
    let mut stack = vec![repo.to_path_buf()];
    let mut scanned = 0usize;
    while let Some(dir) = stack.pop() {
        if scanned > 20_000 {
            break;
        }
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            scanned += 1;
            let path = entry.path();
            let name = entry.file_name().to_string_lossy().to_string();
            if path.is_dir() {
                if !is_ignored_dir(&name) && name != "data" && name != "sessions" && name != "dist" {
                    stack.push(path);
                }
                continue;
            }
            let rel = path
                .strip_prefix(repo)
                .unwrap_or(&path)
                .to_string_lossy()
                .replace('\\', "/");
            files.push(rel);
        }
    }
    files
}

#[derive(Debug, Clone, serde::Serialize)]
pub struct TreeEntry {
    pub name: String,
    pub path: String,
    pub is_dir: bool,
    pub size: u64,
}

#[derive(Debug, Clone, serde::Serialize)]
pub struct RepoFilePayload {
    pub path: String,
    pub content: String,
    pub total_lines: usize,
    pub truncated: bool,
    pub binary: bool,
}

pub fn list_dir_tree(repo_dir: &Path, rel: Option<&str>) -> Result<Vec<TreeEntry>, String> {
    let repo = repo_dir
        .canonicalize()
        .unwrap_or_else(|_| repo_dir.to_path_buf());
    let trimmed = rel.map(str::trim).filter(|s| !s.is_empty() && *s != ".");
    let target = match trimmed {
        Some(path_str) => {
            let p = Path::new(path_str);
            if p.is_absolute() {
                return Err("path must be relative".into());
            }
            if p.components().any(|c| matches!(c, Component::ParentDir)) {
                return Err("path must not contain '..'".into());
            }
            let joined = repo.join(p);
            let canon = joined.canonicalize().unwrap_or(joined);
            if !canon.starts_with(&repo) {
                return Err("path escapes repository".into());
            }
            canon
        }
        None => repo.clone(),
    };
    if !target.is_dir() {
        return Err("not a directory".into());
    }
    let mut entries = Vec::new();
    let rd = fs::read_dir(&target).map_err(|e| format!("read dir failed: {e}"))?;
    for entry in rd.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if is_ignored_dir(&name) {
            continue;
        }
        let path = entry.path();
        let is_dir = path.is_dir();
        let size = if is_dir {
            0
        } else {
            entry.metadata().map(|m| m.len()).unwrap_or(0)
        };
        let rel_path = path
            .strip_prefix(&repo)
            .unwrap_or(&path)
            .to_string_lossy()
            .replace('\\', "/");
        entries.push(TreeEntry {
            name,
            path: rel_path,
            is_dir,
            size,
        });
    }
    entries.sort_by(|a, b| {
        b.is_dir
            .cmp(&a.is_dir)
            .then_with(|| a.name.to_ascii_lowercase().cmp(&b.name.to_ascii_lowercase()))
    });
    entries.truncate(500);
    Ok(entries)
}

pub fn read_repo_file(repo_dir: &Path, rel: &str) -> Result<RepoFilePayload, String> {
    let repo = repo_dir
        .canonicalize()
        .unwrap_or_else(|_| repo_dir.to_path_buf());
    let clean = rel.trim();
    if clean.is_empty() {
        return Err("path is required".into());
    }
    let p = Path::new(clean);
    if p.is_absolute() || p.components().any(|c| matches!(c, Component::ParentDir)) {
        return Err("invalid repository file path".into());
    }
    let joined = repo.join(p);
    let canon = joined.canonicalize().unwrap_or(joined);
    if !canon.starts_with(&repo) {
        return Err("path escapes repository".into());
    }
    if !canon.is_file() {
        return Err("not a file".into());
    }
    let bytes = fs::read(&canon).map_err(|e| format!("read failed: {e}"))?;
    if bytes.iter().take(8192).any(|b| *b == 0) {
        return Ok(RepoFilePayload {
            path: clean.to_string(),
            content: String::new(),
            total_lines: 0,
            truncated: false,
            binary: true,
        });
    }
    let full = String::from_utf8_lossy(&bytes).into_owned();
    let total_lines = full.lines().count();
    const MAX_UI_BYTES: usize = 200_000;
    let truncated = full.len() > MAX_UI_BYTES;
    let content: String = if truncated {
        full.chars().take(MAX_UI_BYTES).collect()
    } else {
        full
    };
    Ok(RepoFilePayload {
        path: clean.to_string(),
        content,
        total_lines,
        truncated,
        binary: false,
    })
}
