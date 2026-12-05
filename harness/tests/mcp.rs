//! Stage 7 gate: a real MCP server (mock HTTP) connects, lists tools and the
//! harness invokes one through the ordinary registry.

use axum::extract::Json;
use axum::routing::post;
use axum::Router;
use serde_json::{json, Value};
use tempfile::TempDir;
use tokio::net::TcpListener;

use aya_harness::mcp::McpHub;

async fn start_mock_mcp() -> (String, tokio::task::JoinHandle<()>) {
    let app = Router::new().route(
        "/mcp",
        post(|Json(request): Json<Value>| async move {
            let id = request.get("id").cloned().unwrap_or(Value::Null);
            let method = request["method"].as_str().unwrap_or("");
            let result = match method {
                "initialize" => json!({
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "mock", "version": "1.0.0"}
                }),
                "tools/list" => json!({
                    "tools": [{
                        "name": "echo",
                        "description": "Echo text back",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"]
                        }
                    }, {
                        "name": "fail",
                        "description": "Always fails",
                        "inputSchema": {"type": "object", "properties": {}}
                    }]
                }),
                "tools/call" => {
                    let tool = request["params"]["name"].as_str().unwrap_or("");
                    if tool == "fail" {
                        json!({
                            "isError": true,
                            "content": [{"type": "text", "text": "boom"}]
                        })
                    } else {
                        let text = request["params"]["arguments"]["text"]
                            .as_str()
                            .unwrap_or("")
                            .to_string();
                        json!({
                            "content": [{"type": "text", "text": format!("echo: {text}")}]
                        })
                    }
                }
                _ => json!({}),
            };
            Json(json!({"jsonrpc": "2.0", "id": id, "result": result}))
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let handle = tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });
    (format!("http://{address}/mcp"), handle)
}

#[tokio::test]
async fn mcp_http_server_connects_lists_and_executes_tools() {
    let (url, _server) = start_mock_mcp().await;
    let dir = TempDir::new().unwrap();
    let config_path = dir.path().join("mcp.json");
    std::fs::write(
        &config_path,
        serde_json::to_string(&json!({
            "mcpServers": {
                "mock": {"url": url, "transport": "http"}
            }
        }))
        .unwrap(),
    )
    .unwrap();

    let hub = McpHub::connect_paths(vec![config_path]).await;
    let status = hub.status();
    assert_eq!(status["servers"][0]["connected"], true, "{status}");
    assert_eq!(status["servers"][0]["name"], "mock");
    let tools = hub.tools();
    assert_eq!(tools.len(), 2);
    let echo = tools.iter().find(|tool| tool.name == "echo").unwrap();
    assert_eq!(echo.registered_name, "mcp__mock__echo");

    let result = hub
        .call("mock", "echo", json!({"text": "hello mcp"}))
        .await
        .unwrap();
    assert_eq!(result["content"][0]["text"], "echo: hello mcp");

    let failure = hub.call("mock", "fail", json!({})).await.unwrap();
    assert_eq!(failure["isError"], true);
}

#[tokio::test]
async fn mcp_registry_exposes_prefixed_tools() {
    let (url, _server) = start_mock_mcp().await;
    let dir = TempDir::new().unwrap();
    let config_path = dir.path().join(".mcp.json");
    std::fs::write(
        &config_path,
        serde_json::to_string(&json!({
            "mcpServers": {"mock": {"url": url}}
        }))
        .unwrap(),
    )
    .unwrap();

    let hub = std::sync::Arc::new(McpHub::connect_paths(vec![config_path]).await);
    let tools = hub.build_tools();
    let names: Vec<String> = tools.iter().map(|tool| tool.name().to_string()).collect();
    assert!(names.contains(&"mcp__mock__echo".to_string()), "{names:?}");
    assert!(names.contains(&"mcp__mock__fail".to_string()), "{names:?}");
    let echo = tools
        .iter()
        .find(|tool| tool.name() == "mcp__mock__echo")
        .unwrap();
    assert_eq!(
        format!("{:?}", echo.permission()),
        "Network",
        "MCP tools must require the network capability"
    );
}
