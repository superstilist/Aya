//! Stage 7 — Model Context Protocol client.
//!
//! Supports the two transports that matter in practice:
//!
//! * `stdio` — the server is a child process speaking newline-delimited
//!   JSON-RPC 2.0 on stdin/stdout.
//! * `http` / `sse` / `streamable-http` — JSON-RPC over POST, with SSE response
//!   parsing for streamable servers.
//!
//! Config discovery reads the same files other agents use:
//! `<data>/mcp.json`, `<repo>/.mcp.json`, `<repo>/.claude/settings.json`,
//! `<repo>/.cursor/mcp.json`, `<repo>/.claude.json`, plus `AYA_MCP_CONFIG`.
//! No config is read twice and no server is auto-approved: every MCP tool
//! carries the `network` capability, so the permission gate applies.

use std::collections::{BTreeMap, HashSet};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, Command};
use tokio::sync::Mutex;

use crate::config::HarnessConfig;
use crate::tools::{Tool, ToolContext, ToolPermission, ToolResult};

const PROTOCOL_VERSION: &str = "2024-11-05";
const CONNECT_TIMEOUT: Duration = Duration::from_secs(20);
const CALL_TIMEOUT: Duration = Duration::from_secs(90);
const MAX_TOOL_DESCRIPTION: usize = 4_000;

#[derive(Debug, Clone, Deserialize, Serialize, Default)]
pub struct McpServerConfig {
    #[serde(default)]
    pub command: Option<String>,
    #[serde(default)]
    pub args: Vec<String>,
    #[serde(default)]
    pub env: BTreeMap<String, String>,
    #[serde(default)]
    pub url: Option<String>,
    #[serde(default, alias = "transport")]
    pub kind: Option<String>,
    #[serde(default)]
    pub headers: BTreeMap<String, String>,
    #[serde(default)]
    pub cwd: Option<String>,
}

#[derive(Debug, Clone, Deserialize, Serialize, Default)]
pub struct McpConfigFile {
    #[serde(default, alias = "mcpServers", alias = "servers")]
    pub servers: BTreeMap<String, McpServerConfig>,
}

#[derive(Debug, Clone, Serialize)]
pub struct McpToolInfo {
    pub server: String,
    pub name: String,
    pub registered_name: String,
    pub description: String,
    pub transport: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct McpServerStatus {
    pub name: String,
    pub transport: String,
    pub connected: bool,
    pub error: Option<String>,
    pub tools: Vec<String>,
}

struct McpToolDef {
    server: String,
    remote_name: String,
    registered_name: String,
    description: String,
    schema: Value,
}

struct McpServer {
    name: String,
    transport: Transport,
}

enum Transport {
    Stdio(Mutex<StdioConn>),
    Http(HttpConn),
}

struct StdioConn {
    child: Child,
    stdin: tokio::process::ChildStdin,
    stdout: BufReader<tokio::process::ChildStdout>,
    next_id: u64,
}

struct HttpConn {
    client: reqwest::Client,
    url: String,
    headers: BTreeMap<String, String>,
    next_id: AtomicU64,
    session_id: Mutex<Option<String>>,
}

/// A live MCP hub. Construct once at startup, then share through `Arc`.
pub struct McpHub {
    servers: Vec<McpServer>,
    tools: Vec<McpToolDef>,
    status: Vec<McpServerStatus>,
    errors: Vec<String>,
}

impl McpHub {
    /// A hub with no servers (tests, or a deployment with MCP disabled).
    pub fn empty() -> Self {
        Self {
            servers: Vec::new(),
            tools: Vec::new(),
            status: Vec::new(),
            errors: Vec::new(),
        }
    }

    pub async fn connect_default(config: &HarnessConfig) -> Self {
        let mut paths: Vec<PathBuf> = Vec::new();
        if let Ok(raw) = std::env::var("AYA_MCP_CONFIG") {
            for path in std::env::split_paths(&raw) {
                if !path.as_os_str().is_empty() {
                    paths.push(path);
                }
            }
        }
        paths.extend(default_config_paths(&config.repo_dir, &config.data_dir));
        Self::connect_paths(paths).await
    }

    pub async fn connect_paths(paths: Vec<PathBuf>) -> Self {
        let mut merged: BTreeMap<String, McpServerConfig> = BTreeMap::new();
        let mut errors: Vec<String> = Vec::new();
        let mut seen: HashSet<PathBuf> = HashSet::new();
        for path in paths {
            let canonical = std::fs::canonicalize(&path).unwrap_or_else(|_| path.clone());
            if !seen.insert(canonical) || !path.is_file() {
                continue;
            }
            let text = match std::fs::read_to_string(&path) {
                Ok(text) => text,
                Err(error) => {
                    errors.push(format!("{}: {error}", path.display()));
                    continue;
                }
            };
            let value: Value = match serde_json::from_str(&text) {
                Ok(value) => value,
                Err(error) => {
                    errors.push(format!("{}: invalid JSON ({error})", path.display()));
                    continue;
                }
            };
            let section = value
                .get("mcpServers")
                .or_else(|| value.get("mcp_servers"))
                .or_else(|| value.get("servers"))
                .cloned()
                .unwrap_or(Value::Null);
            if section.is_null() {
                continue;
            }
            match serde_json::from_value::<BTreeMap<String, McpServerConfig>>(section) {
                Ok(servers) => {
                    for (name, config) in servers {
                        merged.entry(name).or_insert(config);
                    }
                }
                Err(error) => errors.push(format!("{}: {error}", path.display())),
            }
        }

        let mut hub = Self {
            servers: Vec::new(),
            tools: Vec::new(),
            status: Vec::new(),
            errors,
        };
        for (name, config) in merged {
            match tokio::time::timeout(CONNECT_TIMEOUT, connect_server(&name, &config)).await {
                Ok(Ok((server, tools, transport))) => {
                    let tool_names = tools.iter().map(|tool| tool.remote_name.clone()).collect();
                    hub.tools.extend(tools);
                    hub.status.push(McpServerStatus {
                        name: name.clone(),
                        transport: transport.to_string(),
                        connected: true,
                        error: None,
                        tools: tool_names,
                    });
                    hub.servers.push(server);
                }
                Ok(Err(error)) => {
                    tracing::warn!("MCP server '{}' failed: {}", name, error);
                    hub.status.push(McpServerStatus {
                        name,
                        transport: "unknown".into(),
                        connected: false,
                        error: Some(error),
                        tools: Vec::new(),
                    });
                }
                Err(_) => {
                    let error = format!("connection timed out after {}s", CONNECT_TIMEOUT.as_secs());
                    tracing::warn!("MCP server '{}' failed: {}", name, error);
                    hub.status.push(McpServerStatus {
                        name,
                        transport: "unknown".into(),
                        connected: false,
                        error: Some(error),
                        tools: Vec::new(),
                    });
                }
            }
        }
        hub
    }

    pub fn tools(&self) -> Vec<McpToolInfo> {
        self.tools
            .iter()
            .map(|tool| McpToolInfo {
                server: tool.server.clone(),
                name: tool.remote_name.clone(),
                registered_name: tool.registered_name.clone(),
                description: tool.description.clone(),
                transport: self
                    .status
                    .iter()
                    .find(|status| status.name == tool.server)
                    .map(|status| status.transport.clone())
                    .unwrap_or_else(|| "unknown".into()),
            })
            .collect()
    }

    pub fn status(&self) -> Value {
        json!({
            "servers": self.status,
            "tools": self.tools(),
            "errors": self.errors,
        })
    }

    pub fn build_tools(self: &Arc<Self>) -> Vec<Arc<dyn Tool>> {
        let mut out: Vec<Arc<dyn Tool>> = Vec::new();
        for tool in &self.tools {
            out.push(Arc::new(McpTool {
                hub: self.clone(),
                server: tool.server.clone(),
                remote_name: tool.remote_name.clone(),
                registered_name: tool.registered_name.clone(),
                description: tool.description.clone(),
                schema: tool.schema.clone(),
            }));
        }
        out
    }

    pub async fn call(&self, server: &str, tool: &str, arguments: Value) -> Result<Value, String> {
        let entry = self
            .servers
            .iter()
            .find(|entry| entry.name == server)
            .ok_or_else(|| format!("MCP server '{server}' is not connected"))?;
        let params = json!({"name": tool, "arguments": arguments});
        match &entry.transport {
            Transport::Stdio(conn) => {
                let mut conn = conn.lock().await;
                conn.request("tools/call", params).await
            }
            Transport::Http(conn) => conn.request("tools/call", params).await,
        }
    }
}

fn default_config_paths(repo_dir: &Path, data_dir: &Path) -> Vec<PathBuf> {
    let mut paths = vec![
        data_dir.join("mcp.json"),
        data_dir.join("ext/mcp.json"),
        repo_dir.join(".mcp.json"),
        repo_dir.join(".claude/settings.json"),
        repo_dir.join(".claude.json"),
        repo_dir.join(".cursor/mcp.json"),
        repo_dir.join("claude_desktop_config.json"),
    ];
    if let Some(home) = std::env::var_os("HOME").or_else(|| std::env::var_os("USERPROFILE")) {
        let home = PathBuf::from(home);
        paths.push(home.join(".claude.json"));
        paths.push(home.join(".claude/settings.json"));
    }
    paths
}

async fn connect_server(
    name: &str,
    config: &McpServerConfig,
) -> Result<(McpServer, Vec<McpToolDef>, &'static str), String> {
    if let Some(command) = config
        .command
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
    {
        let mut conn = StdioConn::spawn(name, command, config).await?;
        conn.initialize().await?;
        let tools = conn.list_tools(name).await?;
        return Ok((
            McpServer {
                name: name.to_string(),
                transport: Transport::Stdio(Mutex::new(conn)),
            },
            tools,
            "stdio",
        ));
    }
    if let Some(url) = config
        .url
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
    {
        let conn = HttpConn::new(url, config)?;
        conn.initialize().await?;
        let tools = conn.list_tools(name).await?;
        let label = match config.kind.as_deref().unwrap_or("http") {
            "sse" => "sse",
            _ => "http",
        };
        return Ok((
            McpServer {
                name: name.to_string(),
                transport: Transport::Http(conn),
            },
            tools,
            label,
        ));
    }
    Err("server config needs either `command` (stdio) or `url` (http)".into())
}

impl StdioConn {
    async fn spawn(
        name: &str,
        command: &str,
        config: &McpServerConfig,
    ) -> Result<Self, String> {
        let mut child = Command::new(command);
        child.args(&config.args);
        child.stdin(Stdio::piped());
        child.stdout(Stdio::piped());
        child.stderr(Stdio::null());
        child.kill_on_drop(true);
        if let Some(cwd) = config.cwd.as_deref() {
            child.current_dir(cwd);
        }
        for (key, value) in &config.env {
            child.env(key, value);
        }
        let mut child = child
            .spawn()
            .map_err(|error| format!("spawn '{command}': {error}"))?;
        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| format!("MCP server '{name}' has no stdin"))?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| format!("MCP server '{name}' has no stdout"))?;
        Ok(Self {
            child,
            stdin,
            stdout: BufReader::new(stdout),
            next_id: 1,
        })
    }

    fn take_id(&mut self) -> u64 {
        let id = self.next_id;
        self.next_id += 1;
        id
    }

    async fn write_message(&mut self, value: &Value) -> Result<(), String> {
        let mut line = serde_json::to_string(value).map_err(|error| error.to_string())?;
        line.push('\n');
        self.stdin
            .write_all(line.as_bytes())
            .await
            .map_err(|error| format!("write: {error}"))?;
        self.stdin
            .flush()
            .await
            .map_err(|error| format!("flush: {error}"))
    }

    async fn request(&mut self, method: &str, params: Value) -> Result<Value, String> {
        let id = self.take_id();
        self.write_message(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        }))
        .await?;
        let deadline = tokio::time::Instant::now() + CALL_TIMEOUT;
        loop {
            let mut line = String::new();
            let read = tokio::time::timeout_at(deadline, self.stdout.read_line(&mut line))
                .await
                .map_err(|_| format!("timed out waiting for '{method}'"))?
                .map_err(|error| format!("read: {error}"))?;
            if read == 0 {
                let status = self.child.try_wait().ok().flatten();
                return Err(format!(
                    "MCP server closed stdout while waiting for '{method}' ({status:?})"
                ));
            }
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let value: Value = match serde_json::from_str(trimmed) {
                Ok(value) => value,
                Err(_) => continue,
            };
            let response_id = value.get("id").and_then(Value::as_u64);
            if response_id == Some(id) {
                return jsonrpc_result(value, method);
            }
            if response_id.is_some() && value.get("method").is_some() {
                // Server-to-client request (sampling/roots). Answer politely so
                // the server does not block waiting for us.
                let response = json!({
                    "jsonrpc": "2.0",
                    "id": value["id"].clone(),
                    "error": {"code": -32601, "message": "client does not support this method"},
                });
                let _ = self.write_message(&response).await;
            }
        }
    }

    async fn initialize(&mut self) -> Result<(), String> {
        let result = self
            .request(
                "initialize",
                json!({
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "aya-harness", "version": env!("CARGO_PKG_VERSION")}
                }),
            )
            .await?;
        if result.get("protocolVersion").is_none() && result.get("serverInfo").is_none() {
            return Err(format!("unexpected initialize response: {result}"));
        }
        self.write_message(&json!({
            "jsonrpc": "2.0",
            "method": "notifications/initialized"
        }))
        .await?;
        Ok(())
    }

    async fn list_tools(&mut self, server: &str) -> Result<Vec<McpToolDef>, String> {
        let result = self.request("tools/list", json!({})).await?;
        Ok(parse_tools(server, &result, "stdio"))
    }
}

impl HttpConn {
    fn new(url: &str, config: &McpServerConfig) -> Result<Self, String> {
        let client = reqwest::Client::builder()
            .timeout(CALL_TIMEOUT)
            .build()
            .map_err(|error| format!("http client: {error}"))?;
        Ok(Self {
            client,
            url: url.to_string(),
            headers: config.headers.clone(),
            next_id: AtomicU64::new(1),
            session_id: Mutex::new(None),
        })
    }

    async fn post(&self, value: &Value) -> Result<reqwest::Response, String> {
        let mut request = self.client.post(&self.url).json(value);
        for (key, header) in &self.headers {
            request = request.header(key.as_str(), header.as_str());
        }
        request = request.header("Accept", "application/json, text/event-stream");
        if let Some(session) = self.session_id.lock().await.clone() {
            request = request.header("Mcp-Session-Id", session);
        }
        request
            .send()
            .await
            .map_err(|error| format!("request failed: {error}"))
    }

    async fn request(&self, method: &str, params: Value) -> Result<Value, String> {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let response = self
            .post(&json!({
                "jsonrpc": "2.0",
                "id": id,
                "method": method,
                "params": params,
            }))
            .await?;
        if let Some(session) = response
            .headers()
            .get("mcp-session-id")
            .and_then(|value| value.to_str().ok())
        {
            *self.session_id.lock().await = Some(session.to_string());
        }
        let status = response.status();
        if status == reqwest::StatusCode::ACCEPTED {
            return Ok(Value::Null);
        }
        if !status.is_success() {
            let body = response.text().await.unwrap_or_default();
            return Err(format!(
                "HTTP {}: {}",
                status.as_u16(),
                body.chars().take(400).collect::<String>()
            ));
        }
        let content_type = response
            .headers()
            .get(reqwest::header::CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .unwrap_or("")
            .to_string();
        let body = response
            .text()
            .await
            .map_err(|error| format!("read body: {error}"))?;
        if content_type.contains("text/event-stream") || body.trim_start().starts_with("event:") {
            let value = parse_sse_response(&body, id)?;
            return jsonrpc_result(value, method);
        }
        let value: Value = serde_json::from_str(&body)
            .map_err(|error| format!("invalid JSON-RPC response: {error}"))?;
        jsonrpc_result(value, method)
    }

    async fn initialize(&self) -> Result<(), String> {
        let result = self
            .request(
                "initialize",
                json!({
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "aya-harness", "version": env!("CARGO_PKG_VERSION")}
                }),
            )
            .await?;
        if result.get("protocolVersion").is_none() && result.get("serverInfo").is_none() {
            return Err(format!("unexpected initialize response: {result}"));
        }
        let response = self
            .post(&json!({
                "jsonrpc": "2.0",
                "method": "notifications/initialized"
            }))
            .await?;
        let _ = response.status();
        Ok(())
    }

    async fn list_tools(&self, server: &str) -> Result<Vec<McpToolDef>, String> {
        let result = self.request("tools/list", json!({})).await?;
        Ok(parse_tools(server, &result, "http"))
    }
}

fn jsonrpc_result(value: Value, method: &str) -> Result<Value, String> {
    if let Some(error) = value.get("error") {
        let message = error
            .get("message")
            .and_then(Value::as_str)
            .unwrap_or("unknown JSON-RPC error");
        return Err(format!("{method} failed: {message}"));
    }
    Ok(value.get("result").cloned().unwrap_or(Value::Null))
}

fn parse_sse_response(body: &str, id: u64) -> Result<Value, String> {
    let mut data = String::new();
    for line in body.lines() {
        let line = line.trim_end_matches('\r');
        if let Some(rest) = line.strip_prefix("data:") {
            data.push_str(rest.trim_start());
            data.push('\n');
        } else if line.is_empty() && !data.trim().is_empty() {
            if let Ok(value) = serde_json::from_str::<Value>(data.trim()) {
                if value.get("id").and_then(Value::as_u64) == Some(id) {
                    return Ok(value);
                }
            }
            data.clear();
        }
    }
    if !data.trim().is_empty() {
        if let Ok(value) = serde_json::from_str::<Value>(data.trim()) {
            if value.get("id").and_then(Value::as_u64) == Some(id)
                || value.get("result").is_some()
                || value.get("error").is_some()
            {
                return Ok(value);
            }
        }
    }
    Err(format!("SSE stream contained no response for id {id}"))
}

fn parse_tools(server: &str, result: &Value, transport: &str) -> Vec<McpToolDef> {
    let _ = transport;
    result
        .get("tools")
        .and_then(Value::as_array)
        .map(|tools| {
            tools
                .iter()
                .filter_map(|tool| {
                    let remote_name = tool.get("name").and_then(Value::as_str)?;
                    let registered_name = format!(
                        "mcp__{}__{}",
                        sanitize_name(server),
                        sanitize_name(remote_name)
                    );
                    Some(McpToolDef {
                        server: server.to_string(),
                        remote_name: remote_name.to_string(),
                        registered_name,
                        description: tool
                            .get("description")
                            .and_then(Value::as_str)
                            .unwrap_or("MCP tool")
                            .chars()
                            .take(MAX_TOOL_DESCRIPTION)
                            .collect(),
                        schema: tool
                            .get("inputSchema")
                            .or_else(|| tool.get("input_schema"))
                            .cloned()
                            .unwrap_or_else(|| json!({"type": "object", "properties": {}})),
                    })
                })
                .collect()
        })
        .unwrap_or_default()
}

fn sanitize_name(value: &str) -> String {
    let mut out: String = value
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' {
                ch
            } else {
                '_'
            }
        })
        .collect();
    if out.is_empty() {
        out.push_str("mcp");
    }
    out
}

fn render_tool_result(value: &Value) -> Result<String, String> {
    if value.get("isError").and_then(Value::as_bool) == Some(true) {
        return Err(render_content(value));
    }
    if let Some(content) = value.get("content").and_then(Value::as_array) {
        let text = content
            .iter()
            .filter_map(|item| match item.get("type").and_then(Value::as_str) {
                Some("text") => item.get("text").and_then(Value::as_str).map(str::to_string),
                _ => item
                    .get("text")
                    .and_then(Value::as_str)
                    .map(str::to_string)
                    .or_else(|| Some(format!("[{} content]", item["type"]))),
            })
            .collect::<Vec<_>>()
            .join("\n");
        if !text.trim().is_empty() {
            return Ok(text);
        }
    }
    if let Some(structured) = value.get("structuredContent") {
        return Ok(serde_json::to_string_pretty(structured).unwrap_or_default());
    }
    Ok(serde_json::to_string_pretty(value).unwrap_or_default())
}

fn render_content(value: &Value) -> String {
    value
        .get("content")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.get("text").and_then(Value::as_str))
                .collect::<Vec<_>>()
                .join("\n")
        })
        .unwrap_or_else(|| "MCP tool returned an error".into())
}

/// A tool exposed by an MCP server, registered into the harness registry.
pub struct McpTool {
    hub: Arc<McpHub>,
    server: String,
    remote_name: String,
    registered_name: String,
    description: String,
    schema: Value,
}

impl McpTool {
    pub fn registered_name(&self) -> &str {
        &self.registered_name
    }
}

#[async_trait]
impl Tool for McpTool {
    fn name(&self) -> &str {
        &self.registered_name
    }

    fn description(&self) -> &str {
        &self.description
    }

    fn schema(&self) -> Value {
        self.schema.clone()
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Network
    }

    async fn execute(&self, _ctx: &ToolContext, args: &Value) -> ToolResult {
        match self.hub.call(&self.server, &self.remote_name, args.clone()).await {
            Ok(value) => match render_tool_result(&value) {
                Ok(text) => ToolResult::ok(text),
                Err(error) => ToolResult::fail(error),
            },
            Err(error) => ToolResult::fail(format!("MCP call failed: {error}")),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_mcp_config_and_tool_lists() {
        let config: McpConfigFile = serde_json::from_str(
            r#"{"mcpServers":{"echo":{"command":"npx","args":["-y","mcp-echo"]},"web":{"url":"https://example.test/mcp","transport":"sse","headers":{"Authorization":"Bearer x"}}}}"#,
        )
        .unwrap();
        assert_eq!(config.servers.len(), 2);
        assert_eq!(config.servers["echo"].args.len(), 2);
        assert_eq!(config.servers["web"].kind.as_deref(), Some("sse"));
        assert_eq!(
            config.servers["web"].headers.get("Authorization").unwrap(),
            "Bearer x"
        );
    }

    #[test]
    fn sanitizes_registered_tool_names() {
        assert_eq!(sanitize_name("my server/tool"), "my_server_tool");
        assert_eq!(sanitize_name("ok_name-1"), "ok_name-1");
    }

    #[test]
    fn parses_sse_json_rpc_response() {
        let body = "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":7,\"result\":{\"ok\":true}}\n\n";
        let value = parse_sse_response(body, 7).unwrap();
        assert_eq!(value["result"]["ok"], true);
    }

    #[test]
    fn renders_text_and_error_content() {
        let ok = json!({"content":[{"type":"text","text":"hello"}]});
        assert_eq!(render_tool_result(&ok).unwrap(), "hello");
        let err = json!({"isError":true,"content":[{"type":"text","text":"boom"}]});
        assert_eq!(render_tool_result(&err).unwrap_err(), "boom");
    }
}
