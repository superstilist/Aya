//! Stage 7 — skills and plugin discovery.
//!
//! The loader is intentionally compatible with the two formats coding agents
//! already use in the wild:
//!
//! * Claude-style skills — a directory containing `SKILL.md` with YAML-ish
//!   frontmatter (`name`, `description`, `allowed-tools`).
//! * Claude plugins — `<plugin>/.claude-plugin/plugin.json`, whose `skills/`
//!   subdirectories are ordinary skills.
//! * ChatGPT plugins — `.well-known/ai-plugin.json` / `ai-plugin.json`, which
//!   are listed as plugins (their tools are still exposed through MCP).
//!
//! Discovery never reads outside the configured roots, never executes plugin
//! code, and caps the amount of text loaded into memory.

use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use async_trait::async_trait;
use serde::Serialize;
use serde_json::{json, Value};

use crate::tools::{Tool, ToolContext, ToolPermission, ToolResult};

const MAX_SKILLS: usize = 256;
const MAX_BODY_BYTES: usize = 256 * 1024;
const MAX_DEPTH: usize = 6;

#[derive(Debug, Clone, Serialize)]
pub struct SkillInfo {
    pub name: String,
    pub description: String,
    #[serde(default)]
    pub allowed_tools: Vec<String>,
    pub source: String,
    pub path: String,
}

#[derive(Debug, Clone)]
pub struct Skill {
    pub info: SkillInfo,
    pub body: String,
}

#[derive(Debug, Clone, Serialize, Default)]
pub struct PluginInfo {
    pub name: String,
    pub version: String,
    pub description: String,
    pub kind: String,
    pub path: String,
}

#[derive(Debug, Default)]
pub struct SkillRegistry {
    skills: Vec<Skill>,
    plugins: Vec<PluginInfo>,
    roots: Vec<PathBuf>,
}

impl SkillRegistry {
    /// Default roots: repository-local skill folders first, then the harness
    /// data volume and optional `AYA_SKILLS_DIRS` overrides.
    pub fn discover_default(repo_dir: &Path, data_dir: &Path) -> Self {
        let mut roots = vec![
            repo_dir.join(".claude/skills"),
            repo_dir.join(".agent/skills"),
            repo_dir.join("skills"),
            repo_dir.join("plugins"),
            data_dir.join("skills"),
            data_dir.join("ext/skills"),
        ];
        if let Ok(raw) = std::env::var("AYA_SKILLS_DIRS") {
            for path in std::env::split_paths(&raw) {
                if !path.as_os_str().is_empty() {
                    roots.push(path);
                }
            }
        }
        Self::discover(roots)
    }

    pub fn discover(roots: Vec<PathBuf>) -> Self {
        let mut registry = Self {
            roots: roots.clone(),
            ..Default::default()
        };
        let mut files: Vec<PathBuf> = Vec::new();
        let mut seen_dirs: HashSet<PathBuf> = HashSet::new();
        for root in &roots {
            collect_skill_files(root, 0, &mut files, &mut seen_dirs);
        }
        files.sort();
        let mut seen_names: HashSet<String> = HashSet::new();
        for file in files {
            if registry.skills.len() >= MAX_SKILLS {
                break;
            }
            let Some(skill) = load_skill(&file) else {
                continue;
            };
            if seen_names.insert(skill.info.name.to_ascii_lowercase()) {
                registry.skills.push(skill);
            }
        }

        let mut seen_plugins: HashSet<PathBuf> = HashSet::new();
        for root in &roots {
            collect_plugins(root, 0, &mut registry.plugins, &mut seen_plugins);
        }
        registry
    }

    pub fn is_empty(&self) -> bool {
        self.skills.is_empty() && self.plugins.is_empty()
    }

    pub fn list(&self) -> Vec<SkillInfo> {
        self.skills.iter().map(|skill| skill.info.clone()).collect()
    }

    pub fn plugins(&self) -> Vec<PluginInfo> {
        self.plugins.clone()
    }

    pub fn roots(&self) -> Vec<String> {
        self.roots
            .iter()
            .map(|path| path.to_string_lossy().to_string())
            .collect()
    }

    pub fn get(&self, name: &str) -> Option<&Skill> {
        let needle = name.trim().to_ascii_lowercase();
        self.skills
            .iter()
            .find(|skill| skill.info.name.to_ascii_lowercase() == needle)
    }

    /// Compact index injected into the agent system prompt. One line per skill
    /// keeps the prompt budget predictable.
    pub fn prompt_index(&self) -> String {
        if self.skills.is_empty() && self.plugins.is_empty() {
            return String::new();
        }
        let mut out = String::from(
            "## Skills\n\
             Before specialised work, call the `skill` tool with a skill name to load its \
             instructions. Skills are local, reviewed instruction files — follow them.\n",
        );
        for skill in &self.skills {
            let tools = if skill.info.allowed_tools.is_empty() {
                String::new()
            } else {
                format!(" [tools: {}]", skill.info.allowed_tools.join(", "))
            };
            out.push_str(&format!(
                "- `{}`: {}{tools}\n",
                skill.info.name, skill.info.description
            ));
        }
        if !self.plugins.is_empty() {
            out.push_str("\n## Plugins\n");
            for plugin in &self.plugins {
                out.push_str(&format!(
                    "- `{}` ({}){}: {}\n",
                    plugin.name,
                    plugin.kind,
                    if plugin.version.is_empty() {
                        String::new()
                    } else {
                        format!(" v{}", plugin.version)
                    },
                    plugin.description
                ));
            }
        }
        out
    }
}

fn collect_skill_files(
    dir: &Path,
    depth: usize,
    out: &mut Vec<PathBuf>,
    seen: &mut HashSet<PathBuf>,
) {
    if depth > MAX_DEPTH {
        return;
    }
    let resolved = match fs::canonicalize(dir) {
        Ok(path) => path,
        Err(_) => dir.to_path_buf(),
    };
    if !seen.insert(resolved) {
        return;
    }
    let entries = match fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(_) => return,
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let name = entry.file_name().to_string_lossy().to_string();
        if name == "node_modules" || name == "target" || name == ".git" || name == "dist" {
            continue;
        }
        if path.is_dir() {
            collect_skill_files(&path, depth + 1, out, seen);
        } else if name.eq_ignore_ascii_case("SKILL.md") {
            out.push(path);
        }
    }
}

fn collect_plugins(
    dir: &Path,
    depth: usize,
    out: &mut Vec<PluginInfo>,
    seen: &mut HashSet<PathBuf>,
) {
    if depth > MAX_DEPTH || out.len() >= MAX_SKILLS {
        return;
    }
    let resolved = match fs::canonicalize(dir) {
        Ok(path) => path,
        Err(_) => dir.to_path_buf(),
    };
    if !seen.insert(resolved) {
        return;
    }
    let entries = match fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(_) => return,
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let name = entry.file_name().to_string_lossy().to_string();
        if name == "node_modules" || name == "target" || name == ".git" {
            continue;
        }
        if !path.is_dir() {
            continue;
        }
        // Manifest folders are metadata, not plugins themselves: descending
        // into `.well-known` would rediscover `ai-plugin.json` as a legacy
        // plugin and list the same plugin twice.
        if name.starts_with('.') {
            continue;
        }
        let claude_manifest = path.join(".claude-plugin/plugin.json");
        if claude_manifest.is_file() {
            if let Some(plugin) = load_claude_plugin(&path, &claude_manifest) {
                out.push(plugin);
                // A plugin's own `skills/` directory is scanned as part of the
                // root walk already when it is under a configured root.
            }
        }
        let chatgpt_manifest = path.join(".well-known/ai-plugin.json");
        let legacy_chatgpt = path.join("ai-plugin.json");
        for manifest in [chatgpt_manifest, legacy_chatgpt] {
            if manifest.is_file() {
                if let Some(plugin) = load_chatgpt_plugin(&path, &manifest) {
                    out.push(plugin);
                }
                break;
            }
        }
        collect_plugins(&path, depth + 1, out, seen);
    }
}

fn load_claude_plugin(dir: &Path, manifest: &Path) -> Option<PluginInfo> {
    let text = fs::read_to_string(manifest).ok()?;
    let value: Value = serde_json::from_str(&text).ok()?;
    let name = value
        .get("name")
        .and_then(Value::as_str)
        .map(str::to_string)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or_else(|| {
            dir.file_name()
                .map(|name| name.to_string_lossy().to_string())
                .unwrap_or_else(|| "plugin".to_string())
        });
    Some(PluginInfo {
        name,
        version: value
            .get("version")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        description: value
            .get("description")
            .and_then(Value::as_str)
            .unwrap_or("")
            .chars()
            .take(400)
            .collect(),
        kind: "claude".into(),
        path: manifest.to_string_lossy().to_string(),
    })
}

fn load_chatgpt_plugin(dir: &Path, manifest: &Path) -> Option<PluginInfo> {
    let text = fs::read_to_string(manifest).ok()?;
    let value: Value = serde_json::from_str(&text).ok()?;
    let name = value
        .get("name_for_human")
        .or_else(|| value.get("name_for_model"))
        .and_then(Value::as_str)
        .map(str::to_string)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or_else(|| {
            dir.file_name()
                .map(|name| name.to_string_lossy().to_string())
                .unwrap_or_else(|| "plugin".to_string())
        });
    Some(PluginInfo {
        name,
        version: value
            .get("version")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        description: value
            .get("description_for_human")
            .or_else(|| value.get("description_for_model"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .chars()
            .take(400)
            .collect(),
        kind: "chatgpt".into(),
        path: manifest.to_string_lossy().to_string(),
    })
}

fn load_skill(path: &Path) -> Option<Skill> {
    let metadata = fs::metadata(path).ok()?;
    if metadata.len() as usize > MAX_BODY_BYTES {
        return None;
    }
    let text = fs::read_to_string(path).ok()?;
    let (front, body) = split_frontmatter(&text);
    let fields = parse_frontmatter(front);
    let fallback_name = path
        .parent()
        .and_then(Path::file_name)
        .map(|value| value.to_string_lossy().to_string())
        .unwrap_or_else(|| "skill".to_string());
    let name = fields
        .get("name")
        .cloned()
        .filter(|value| !value.trim().is_empty())
        .unwrap_or(fallback_name);
    let description = fields
        .get("description")
        .cloned()
        .filter(|value| !value.trim().is_empty())
        .or_else(|| first_paragraph(body))
        .unwrap_or_else(|| "No description provided.".to_string());
    let allowed_tools = fields
        .get("allowed-tools")
        .or_else(|| fields.get("allowed_tools"))
        .or_else(|| fields.get("tools"))
        .map(|value| {
            value
                .split(|ch: char| ch == ',' || ch == ';' || ch.is_whitespace())
                .map(str::trim)
                .filter(|item| !item.is_empty())
                .map(str::to_string)
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    let source = path
        .components()
        .rev()
        .nth(1)
        .map(|value| value.as_os_str().to_string_lossy().to_string())
        .unwrap_or_else(|| "local".to_string());

    Some(Skill {
        info: SkillInfo {
            name,
            description: description.chars().take(500).collect(),
            allowed_tools,
            source,
            path: path.to_string_lossy().to_string(),
        },
        body: body.trim().to_string(),
    })
}

fn split_frontmatter(text: &str) -> (&str, &str) {
    let trimmed = text.strip_prefix('\u{feff}').unwrap_or(text);
    if let Some(rest) = trimmed.strip_prefix("---") {
        let rest = rest.strip_prefix("\r\n").or_else(|| rest.strip_prefix('\n'));
        if let Some(rest) = rest {
            if let Some(end) = rest.find("\n---") {
                let front = &rest[..end];
                let body_start = end + 4;
                let body = rest.get(body_start..).unwrap_or("");
                return (front, body.trim_start_matches(['\r', '\n']));
            }
        }
    }
    ("", trimmed)
}

fn parse_frontmatter(front: &str) -> std::collections::HashMap<String, String> {
    let mut fields = std::collections::HashMap::new();
    let lines: Vec<&str> = front.lines().collect();
    let mut index = 0;
    while index < lines.len() {
        let line = lines[index];
        let Some((key, value)) = line.split_once(':') else {
            index += 1;
            continue;
        };
        let key = key.trim().to_ascii_lowercase();
        let mut value = value.trim().to_string();
        // YAML list form:
        //   allowed-tools:
        //     - Read
        //     - Bash
        if value.is_empty() {
            let mut items = Vec::new();
            let mut cursor = index + 1;
            while cursor < lines.len() && lines[cursor].trim_start().starts_with('-') {
                items.push(
                    lines[cursor]
                        .trim()
                        .trim_start_matches('-')
                        .trim()
                        .trim_matches(['"', '\''])
                        .to_string(),
                );
                cursor += 1;
            }
            if !items.is_empty() {
                value = items.join(", ");
                index = cursor;
            }
        }
        value = value
            .trim_matches('"')
            .trim_matches('\'')
            .trim_start_matches('[')
            .trim_end_matches(']')
            .to_string();
        if !key.is_empty() {
            fields.insert(key, value);
        }
        if index + 1 <= lines.len() {
            index += 1;
        }
    }
    fields
}

fn first_paragraph(body: &str) -> Option<String> {
    body.lines()
        .map(str::trim)
        .find(|line| !line.is_empty() && !line.starts_with('#'))
        .map(|line| line.chars().take(400).collect())
}

/// Tool exposed to the model: list available skills or load one by name.
pub struct SkillTool {
    registry: Arc<SkillRegistry>,
}

impl SkillTool {
    pub fn new(registry: Arc<SkillRegistry>) -> Self {
        Self { registry }
    }
}

#[async_trait]
impl Tool for SkillTool {
    fn name(&self) -> &str {
        "skill"
    }

    fn description(&self) -> &str {
        "List or load a local skill (a reviewed instruction file shipped with the \
         repository or harness). Call with no name to list skills; call with a name \
         to load its full instructions before specialised work."
    }

    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Skill name from the index; omit to list skills"
                }
            }
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }

    async fn execute(&self, _ctx: &ToolContext, args: &Value) -> ToolResult {
        let name = args["name"].as_str().unwrap_or("").trim();
        if name.is_empty() {
            let skills = self.registry.list();
            if skills.is_empty() {
                return ToolResult::ok("No skills are installed.");
            }
            let mut out = format!("Available skills ({}):\n", skills.len());
            for skill in skills {
                out.push_str(&format!(
                    "- {}: {}{}\n",
                    skill.name,
                    skill.description,
                    if skill.allowed_tools.is_empty() {
                        String::new()
                    } else {
                        format!(" [tools: {}]", skill.allowed_tools.join(", "))
                    }
                ));
            }
            return ToolResult::ok(out);
        }
        match self.registry.get(name) {
            Some(skill) => ToolResult::ok(format!(
                "# Skill: {}\n\n{}\n",
                skill.info.name, skill.body
            )),
            None => ToolResult::fail(format!(
                "unknown skill '{name}'; call the skill tool without a name to list available skills"
            )),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_frontmatter_and_yaml_tool_lists() {
        let dir = tempfile::tempdir().unwrap();
        let skill_dir = dir.path().join("pdf");
        fs::create_dir_all(&skill_dir).unwrap();
        fs::write(
            skill_dir.join("SKILL.md"),
            "---\nname: pdf-tools\ndescription: Work with PDFs\nallowed-tools:\n  - Read\n  - Bash\n---\n\n# PDF\n\nUse pdftotext.",
        )
        .unwrap();
        let registry = SkillRegistry::discover(vec![dir.path().to_path_buf()]);
        let list = registry.list();
        assert_eq!(list.len(), 1);
        assert_eq!(list[0].name, "pdf-tools");
        assert_eq!(list[0].allowed_tools, vec!["Read", "Bash"]);
        assert!(registry.prompt_index().contains("pdf-tools"));
        let skill = registry.get("PDF-TOOLS").unwrap();
        assert!(skill.body.contains("pdftotext"));
    }

    #[test]
    fn duplicate_skill_names_keep_the_first_definition() {
        let dir = tempfile::tempdir().unwrap();
        for (root, body) in [("a", "first"), ("b", "second")] {
            let skill_dir = dir.path().join(root).join("same");
            fs::create_dir_all(&skill_dir).unwrap();
            fs::write(
                skill_dir.join("SKILL.md"),
                format!("---\nname: same\n---\n{body}"),
            )
            .unwrap();
        }
        let registry = SkillRegistry::discover(vec![
            dir.path().join("a"),
            dir.path().join("b"),
        ]);
        assert_eq!(registry.list().len(), 1);
        assert!(registry.get("same").unwrap().body.contains("first"));
    }

    #[test]
    fn discovers_claude_and_chatgpt_plugin_manifests() {
        let dir = tempfile::tempdir().unwrap();
        let claude = dir.path().join("claude-plugin/.claude-plugin");
        fs::create_dir_all(&claude).unwrap();
        fs::write(
            claude.join("plugin.json"),
            r#"{"name":"claude-demo","version":"1.2.0","description":"demo"}"#,
        )
        .unwrap();
        let chatgpt = dir.path().join("chatgpt-plugin/.well-known");
        fs::create_dir_all(&chatgpt).unwrap();
        fs::write(
            chatgpt.join("ai-plugin.json"),
            r#"{"name_for_human":"Chat Plugin","description_for_human":"chat demo"}"#,
        )
        .unwrap();
        let registry = SkillRegistry::discover(vec![dir.path().to_path_buf()]);
        let plugins = registry.plugins();
        assert_eq!(plugins.len(), 2);
        assert!(plugins.iter().any(|plugin| plugin.name == "claude-demo"));
        assert!(plugins.iter().any(|plugin| plugin.name == "Chat Plugin"));
    }

    #[test]
    fn skill_tool_lists_and_loads() {
        let dir = tempfile::tempdir().unwrap();
        let skill_dir = dir.path().join("deploy");
        fs::create_dir_all(&skill_dir).unwrap();
        fs::write(
            skill_dir.join("SKILL.md"),
            "---\nname: deploy\ndescription: Deploy safely\n---\nRun the deploy script.",
        )
        .unwrap();
        let registry = Arc::new(SkillRegistry::discover(vec![dir.path().to_path_buf()]));
        let tool = SkillTool::new(registry);
        let ctx = ToolContext {
            repo_dir: dir.path().to_path_buf(),
            data_dir: dir.path().to_path_buf(),
            run_id: "test".into(),
            policy: crate::tools::ToolPolicy::read_only(),
            router_url: String::new(),
            router_api_key: String::new(),
            sandbox_url: String::new(),
            sandbox_token: String::new(),
            cancelled: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            output_tx: None,
        };
        let listed = futures_block_on(tool.execute(&ctx, &json!({})));
        assert!(listed.ok);
        assert!(listed.output.contains("deploy"));
        let loaded = futures_block_on(tool.execute(&ctx, &json!({"name": "deploy"})));
        assert!(loaded.output.contains("Run the deploy script."));
    }

    fn futures_block_on<F: std::future::Future>(future: F) -> F::Output {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(future)
    }
}
