use std::collections::HashSet;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use super::{validate, Tool, ToolContext, ToolPermission, ToolResult};

const MAX_FETCH_CHARS: usize = 50_000;
const MAX_SEARCH_RESULTS: u64 = 20;
const USER_AGENT: &str = "AyaHarness/0.1 (https://github.com/superstilist/aya)";

const SOURCE_ORDER: [&str; 4] = ["exa", "ddg", "wikipedia", "arxiv"];
const AUTO_SOURCES: [&str; 3] = ["exa", "ddg", "wikipedia"];

pub struct WebFetch;

#[async_trait::async_trait]
impl Tool for WebFetch {
    fn name(&self) -> &str {
        "web_fetch"
    }

    fn description(&self) -> &str {
        "Fetch a public URL and return its readable text (HTML tags stripped, truncated)."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Network
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        if !ctx.policy.permits(ToolPermission::Network) {
            return ToolResult::fail("permission denied: network is disabled by policy")
                .with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let url = args["url"].as_str().unwrap_or("").trim();
        if !(url.starts_with("http://") || url.starts_with("https://")) {
            return ToolResult::fail("url must start with http:// or https://")
                .with_duration(started);
        }
        let client = match reqwest::Client::builder()
            .timeout(Duration::from_secs(20))
            .build()
        {
            Ok(client) => client,
            Err(error) => {
                return ToolResult::fail(format!("http client: {error}")).with_duration(started)
            }
        };
        match client
            .get(url)
            .header("User-Agent", USER_AGENT)
            .send()
            .await
        {
            Ok(response) => {
                if !response.status().is_success() {
                    return ToolResult::fail(format!("HTTP {}", response.status()))
                        .with_duration(started);
                }
                let text = response.text().await.unwrap_or_default();
                let text = html_to_text(&text);
                let text: String = text.chars().take(MAX_FETCH_CHARS).collect();
                ToolResult::ok(text).with_duration(started)
            }
            Err(error) => ToolResult::fail(format!("fetch failed: {error}")).with_duration(started),
        }
    }
}

pub struct WebSearch;

#[async_trait::async_trait]
impl Tool for WebSearch {
    fn name(&self) -> &str {
        "web_search"
    }

    fn description(&self) -> &str {
        "Search the web or real images. Supports `search_type: \"web\" | \"news\" | \"images\"` \
         (when `search_type` is `\"images\"`, returns direct image URLs ready for Markdown `![title](url)`)."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "max_results": {"type": "integer", "description": "Max hits to return (1-20, default 8)"},
                "search_type": {"type": "string", "description": "\"web\" (default), \"images\", or \"news\""},
                "sources": {"type": "string", "description": "Optional: auto, exa, ddg, wikipedia, arxiv"}
            },
            "required": ["query"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Network
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        if !ctx.policy.permits(ToolPermission::Network) {
            return ToolResult::fail("permission denied: network is disabled by policy")
                .with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let query = args["query"].as_str().unwrap_or("").trim();
        if query.is_empty() {
            return ToolResult::fail("query is required").with_duration(started);
        }
        let max_results = args["max_results"]
            .as_u64()
            .unwrap_or(8)
            .clamp(1, MAX_SEARCH_RESULTS);
        let raw_type = args["search_type"].as_str().unwrap_or("web").trim().to_ascii_lowercase();

        let client = match reqwest::Client::builder()
            .timeout(Duration::from_secs(20))
            .build()
        {
            Ok(client) => client,
            Err(error) => {
                return ToolResult::fail(format!("http client: {error}")).with_duration(started)
            }
        };

        if matches!(raw_type.as_str(), "image" | "images") {
            return search_images(&client, query, max_results)
                .await
                .with_duration(started);
        }

        let search_type = if raw_type == "news" { "news" } else { "web" };
        let raw_sources = args["sources"]
            .as_str()
            .or_else(|| args["source"].as_str())
            .unwrap_or("auto");
        // `news` is an exa-only mode; force that provider when it is asked for.
        let raw_sources = if search_type == "news"
            && matches!(
                raw_sources.trim().to_ascii_lowercase().as_str(),
                "" | "auto" | "any" | "all"
            ) {
            "exa".to_string()
        } else {
            raw_sources.to_string()
        };
        let sources = resolve_sources(&raw_sources);
        if sources.is_empty() {
            return ToolResult::fail(
                "unknown search source; use exa, ddg, wikipedia, arxiv or auto",
            )
            .with_duration(started);
        }

        let mut hits: Vec<SearchHit> = Vec::new();
        let mut errors: Vec<String> = Vec::new();
        for source in sources {
            let outcome = match source {
                "exa" => {
                    exa_search(
                        &client,
                        &ctx.router_url,
                        &ctx.router_api_key,
                        query,
                        max_results,
                        search_type,
                    )
                    .await
                }
                "ddg" => ddg_search(&client, query, max_results).await,
                "wikipedia" => wikipedia_search(&client, query, max_results).await,
                "arxiv" => arxiv_search(&client, query, max_results).await,
                _ => Err("source is not available".to_string()),
            };
            match outcome {
                Ok(mut found) => {
                    found.truncate(max_results as usize);
                    hits.extend(found);
                }
                Err(error) => errors.push(format!("{source}: {error}")),
            }
        }

        hits = dedupe(hits);
        hits.truncate(max_results as usize);
        let ordered = format_hits(&hits);
        if ordered.is_empty() {
            let mut message = "No search results found.".to_string();
            if !errors.is_empty() {
                message.push_str(&format!(" Sources failed: {}.", errors.join("; ")));
            }
            return ToolResult::fail(message).with_duration(started);
        }

        let mut used: Vec<&str> = Vec::new();
        for hit in &hits {
            if !used.contains(&hit.source) {
                used.push(hit.source);
            }
        }
        let mut output = format!(
            "Search: {query} (sources: {})\n\n{}",
            used.join(", "),
            ordered
        );
        if !errors.is_empty() {
            output.push_str(&format!(
                "\n\n[Note] some sources failed: {}.",
                errors.join("; ")
            ));
        }
        ToolResult::ok(output).with_duration(started)
    }
}

// --- shared search types ----------------------------------------------------

#[derive(Debug, Clone, PartialEq)]
struct SearchHit {
    title: String,
    url: String,
    snippet: String,
    source: &'static str,
    published: String,
}

fn resolve_sources(value: &str) -> Vec<&'static str> {
    let raw = value.trim().to_ascii_lowercase();
    if raw.is_empty() || raw == "auto" || raw == "any" || raw == "all" {
        return AUTO_SOURCES.to_vec();
    }
    let mut resolved: Vec<&'static str> = Vec::new();
    for part in raw.split(|c: char| c == ',' || c.is_whitespace()) {
        let name = part.trim();
        if name.is_empty() {
            continue;
        }
        let candidate = match name {
            "duckduckgo" => "ddg",
            "wiki" => "wikipedia",
            other => other,
        };
        if let Some(source) = SOURCE_ORDER.iter().find(|source| **source == candidate) {
            if !resolved.contains(source) {
                resolved.push(source);
            }
        }
    }
    resolved
}

fn dedupe(hits: Vec<SearchHit>) -> Vec<SearchHit> {
    let mut seen: HashSet<String> = HashSet::new();
    let mut unique: Vec<SearchHit> = Vec::with_capacity(hits.len());
    for hit in hits {
        if seen.insert(normalize_url(&hit.url)) {
            unique.push(hit);
        }
    }
    unique.sort_by_key(|hit| {
        SOURCE_ORDER
            .iter()
            .position(|source| *source == hit.source)
            .unwrap_or(usize::MAX)
    });
    unique.truncate(MAX_SEARCH_RESULTS as usize);
    unique
}

fn normalize_url(url: &str) -> String {
    let mut out = url.trim().to_ascii_lowercase();
    if let Some(index) = out.find('#') {
        out.truncate(index);
    }
    while out.ends_with('/') {
        out.pop();
    }
    out
}

fn format_hits(hits: &[SearchHit]) -> String {
    hits.iter()
        .enumerate()
        .map(|(index, hit)| {
            let title = if hit.title.is_empty() {
                hit.url.as_str()
            } else {
                hit.title.as_str()
            };
            let mut block = format!("{}. {title}\n   {}", index + 1, hit.url);
            if !hit.snippet.is_empty() {
                block.push_str(&format!("\n   {}", hit.snippet));
            }
            if hit.published.is_empty() {
                block.push_str(&format!("\n   [{}]", hit.source));
            } else {
                let date: String = hit.published.chars().take(10).collect();
                block.push_str(&format!("\n   [{} · {}]", hit.source, date));
            }
            block
        })
        .collect::<Vec<_>>()
        .join("\n\n")
}

// --- text helpers (no regex dependency) -------------------------------------

fn find_ci(haystack: &str, needle: &str) -> Option<usize> {
    haystack
        .to_ascii_lowercase()
        .find(&needle.to_ascii_lowercase())
}

fn strip_tags(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut in_tag = false;
    for ch in input.chars() {
        match ch {
            '<' => in_tag = true,
            '>' => in_tag = false,
            _ if !in_tag => out.push(ch),
            _ => {}
        }
    }
    out
}

fn collapse_whitespace(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut last_space = false;
    for ch in input.chars() {
        if ch.is_whitespace() {
            if !last_space {
                out.push(' ');
                last_space = true;
            }
        } else {
            out.push(ch);
            last_space = false;
        }
    }
    out.trim().to_string()
}

fn unescape_html(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let bytes = input.as_bytes();
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == b'&' {
            if let Some(semi) = input[index..].find(';') {
                let entity = &input[index + 1..index + semi];
                let replacement = match entity {
                    "amp" => Some('&'),
                    "lt" => Some('<'),
                    "gt" => Some('>'),
                    "quot" => Some('"'),
                    "apos" | "#39" | "#x27" => Some('\''),
                    "nbsp" => Some(' '),
                    "mdash" => Some('—'),
                    "ndash" => Some('–'),
                    "hellip" => Some('…'),
                    other if other.starts_with('#') => {
                        let code = other[1..].strip_prefix('x').map_or_else(
                            || u32::from_str_radix(&other[1..], 10).ok(),
                            |hex| u32::from_str_radix(hex, 16).ok(),
                        );
                        code.and_then(char::from_u32)
                    }
                    _ => None,
                };
                if let Some(ch) = replacement {
                    out.push(ch);
                    index += semi + 1;
                    continue;
                }
            }
        }
        let ch = input[index..].chars().next().unwrap_or('\0');
        out.push(ch);
        index += ch.len_utf8();
    }
    out
}

fn clean_text(input: &str, limit: usize) -> String {
    let text = collapse_whitespace(&unescape_html(&strip_tags(input)));
    if text.chars().count() > limit {
        let truncated: String = text.chars().take(limit.saturating_sub(1)).collect();
        format!("{truncated}…")
    } else {
        text
    }
}

fn html_to_text(input: &str) -> String {
    collapse_whitespace(&unescape_html(&strip_tags(input)))
}

fn percent_decode(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == b'%' && index + 2 < bytes.len() {
            if let Ok(value) = u8::from_str_radix(&input[index + 1..index + 3], 16) {
                out.push(value);
                index += 3;
                continue;
            }
        }
        if bytes[index] == b'+' {
            out.push(b' ');
        } else {
            out.push(bytes[index]);
        }
        index += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn percent_encode(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for byte in input.bytes() {
        let keep = byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b'~');
        if keep {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

fn attr_value(tag: &str, name: &str) -> Option<String> {
    let lower = tag.to_ascii_lowercase();
    for quote in ['"', '\''] {
        let pattern = format!("{name}={quote}");
        if let Some(index) = lower.find(&pattern) {
            let start = index + pattern.len();
            let rest = &tag[start..];
            if let Some(end) = rest.find(quote) {
                return Some(unescape_html(&rest[..end]));
            }
        }
    }
    None
}

fn xml_tag_value(block: &str, tag: &str) -> Option<String> {
    let open = format!("<{tag}>");
    let close = format!("</{tag}>");
    let start = block.find(&open)? + open.len();
    let end = start + block[start..].find(&close)?;
    Some(unescape_html(block[start..end].trim()))
}

// --- providers --------------------------------------------------------------

async fn get_text(client: &reqwest::Client, url: &str) -> Result<String, String> {
    let response = client
        .get(url)
        .header("User-Agent", USER_AGENT)
        .send()
        .await
        .map_err(|error| error.to_string())?;
    if !response.status().is_success() {
        return Err(format!("HTTP {}", response.status()));
    }
    response.text().await.map_err(|error| error.to_string())
}

async fn exa_search(
    client: &reqwest::Client,
    router_url: &str,
    router_api_key: &str,
    query: &str,
    max_results: u64,
    search_type: &str,
) -> Result<Vec<SearchHit>, String> {
    let base = router_url.trim_end_matches('/');
    let base = base
        .strip_suffix("/chat/completions")
        .unwrap_or(base)
        .strip_suffix("/v1")
        .unwrap_or(base);
    let url = format!("{base}/v1/search");
    let payload = json!({
        "model": "exa",
        "query": query,
        "search_type": search_type,
        "max_results": max_results,
        "search_depth": "basic",
    });
    let mut request = client.post(&url).json(&payload);
    if !router_api_key.is_empty() {
        request = request.bearer_auth(router_api_key);
    }
    let response = request.send().await.map_err(|error| error.to_string())?;
    if !response.status().is_success() {
        return Err(format!("HTTP {}", response.status()));
    }
    let value: Value = response.json().await.map_err(|error| error.to_string())?;
    let rows = value
        .get("results")
        .or_else(|| value.get("data"))
        .and_then(Value::as_array)
        .ok_or_else(|| "no results array".to_string())?;
    Ok(rows
        .iter()
        .filter_map(|row| {
            let url = row
                .get("url")
                .or_else(|| row.get("display_url"))
                .or_else(|| row.get("link"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            if url.is_empty() {
                return None;
            }
            let title = clean_text(
                row.get("title")
                    .or_else(|| row.get("display_url"))
                    .and_then(Value::as_str)
                    .unwrap_or(&url),
                160,
            );
            let snippet = clean_text(
                row.get("snippet")
                    .or_else(|| row.get("text"))
                    .or_else(|| row.get("content"))
                    .or_else(|| row.get("description"))
                    .and_then(Value::as_str)
                    .unwrap_or(""),
                400,
            );
            let published = clean_text(
                row.get("publishedDate")
                    .or_else(|| row.get("published_at"))
                    .or_else(|| row.get("date"))
                    .and_then(Value::as_str)
                    .unwrap_or(""),
                40,
            );
            Some(SearchHit {
                title,
                url,
                snippet,
                source: "exa",
                published,
            })
        })
        .collect())
}

fn decode_ddg_redirect(url: &str) -> String {
    if let Some(index) = url.find("uddg=") {
        let encoded = url[index + "uddg=".len()..].split('&').next().unwrap_or("");
        let decoded = percent_decode(encoded);
        if decoded.starts_with("http://") || decoded.starts_with("https://") {
            return decoded;
        }
    }
    url.to_string()
}

fn parse_ddg(html: &str, max_results: usize) -> Vec<SearchHit> {
    let mut hits = Vec::new();
    let mut cursor = 0usize;
    while hits.len() < max_results {
        let Some(relative) = find_ci(&html[cursor..], "result-link") else {
            break;
        };
        let at = cursor + relative;
        let Some(tag_start) = html[..at].rfind("<a") else {
            break;
        };
        let Some(tag_end) = html[tag_start..].find('>') else {
            break;
        };
        let tag_end = tag_start + tag_end;
        let tag = &html[tag_start..=tag_end];
        let Some(href) = attr_value(tag, "href") else {
            cursor = tag_end + 1;
            continue;
        };
        let url = decode_ddg_redirect(&href);
        if !(url.starts_with("http://") || url.starts_with("https://")) {
            cursor = tag_end + 1;
            continue;
        }
        let body_start = tag_end + 1;
        let Some(close) = find_ci(&html[body_start..], "</a>") else {
            break;
        };
        let title = clean_text(&html[body_start..body_start + close], 160);
        let after_title = body_start + close + 4;
        let snippet = find_ci(&html[after_title..], "result-snippet")
            .and_then(|relative| {
                let segment = &html[after_title + relative..];
                let gt = segment.find('>')?;
                let end = find_ci(segment, "</td>")
                    .or_else(|| find_ci(segment, "</div>"))
                    .unwrap_or(segment.len());
                Some(clean_text(&segment[gt + 1..end.min(segment.len())], 400))
            })
            .unwrap_or_default();
        let title = if title.is_empty() { url.clone() } else { title };
        hits.push(SearchHit {
            title,
            url,
            snippet,
            source: "ddg",
            published: String::new(),
        });
        cursor = after_title;
    }
    hits
}

async fn ddg_search(
    client: &reqwest::Client,
    query: &str,
    max_results: u64,
) -> Result<Vec<SearchHit>, String> {
    let url = format!(
        "https://lite.duckduckgo.com/lite/?q={}",
        percent_encode(query)
    );
    let html = get_text(client, &url).await?;
    Ok(parse_ddg(&html, max_results as usize))
}

fn parse_wikipedia(value: &Value, max_results: usize) -> Vec<SearchHit> {
    let rows = match value.pointer("/query/search").and_then(Value::as_array) {
        Some(rows) => rows,
        None => return Vec::new(),
    };
    rows.iter()
        .take(max_results)
        .filter_map(|row| {
            let title = clean_text(row.get("title").and_then(Value::as_str).unwrap_or(""), 160);
            if title.is_empty() {
                return None;
            }
            let page = percent_encode(&title.replace(' ', "_"));
            Some(SearchHit {
                title: title.clone(),
                url: format!("https://en.wikipedia.org/wiki/{page}"),
                snippet: clean_text(
                    row.get("snippet").and_then(Value::as_str).unwrap_or(""),
                    400,
                ),
                source: "wikipedia",
                published: clean_text(
                    row.get("timestamp").and_then(Value::as_str).unwrap_or(""),
                    40,
                ),
            })
        })
        .collect()
}

async fn wikipedia_search(
    client: &reqwest::Client,
    query: &str,
    max_results: u64,
) -> Result<Vec<SearchHit>, String> {
    let limit = max_results.to_string();
    let params = [
        ("action", "query"),
        ("list", "search"),
        ("srsearch", query),
        ("format", "json"),
        ("srlimit", limit.as_str()),
        ("srprop", "snippet|timestamp|wordcount"),
    ];
    let query_string = params
        .iter()
        .map(|(name, value)| format!("{name}={}", percent_encode(value)))
        .collect::<Vec<_>>()
        .join("&");
    let url = format!("https://en.wikipedia.org/w/api.php?{query_string}");
    let text = get_text(client, &url).await?;
    let value: Value = serde_json::from_str(&text).map_err(|error| error.to_string())?;
    Ok(parse_wikipedia(&value, max_results as usize))
}

fn parse_arxiv(xml: &str, max_results: usize) -> Vec<SearchHit> {
    let mut hits = Vec::new();
    let mut cursor = 0usize;
    while hits.len() < max_results {
        let Some(relative) = find_ci(&xml[cursor..], "<entry>") else {
            break;
        };
        let start = cursor + relative + "<entry>".len();
        let Some(end_relative) = find_ci(&xml[start..], "</entry>") else {
            break;
        };
        let end = start + end_relative;
        let block = &xml[start..end];
        cursor = end + "</entry>".len();
        let Some(url) = xml_tag_value(block, "id") else {
            continue;
        };
        if url.is_empty() {
            continue;
        }
        let title = clean_text(&xml_tag_value(block, "title").unwrap_or_default(), 200);
        hits.push(SearchHit {
            title: if title.is_empty() { url.clone() } else { title },
            url,
            snippet: clean_text(&xml_tag_value(block, "summary").unwrap_or_default(), 500),
            source: "arxiv",
            published: clean_text(&xml_tag_value(block, "published").unwrap_or_default(), 40),
        });
    }
    hits
}

async fn arxiv_search(
    client: &reqwest::Client,
    query: &str,
    max_results: u64,
) -> Result<Vec<SearchHit>, String> {
    let search_query = format!("all:{query}");
    let limit = max_results.to_string();
    let params = [
        ("search_query", search_query.as_str()),
        ("start", "0"),
        ("max_results", limit.as_str()),
        ("sortBy", "relevance"),
        ("sortOrder", "descending"),
    ];
    let query_string = params
        .iter()
        .map(|(name, value)| format!("{name}={}", percent_encode(value)))
        .collect::<Vec<_>>()
        .join("&");
    let url = format!("https://export.arxiv.org/api/query?{query_string}");
    let text = get_text(client, &url).await?;
    Ok(parse_arxiv(&text, max_results as usize))
}

async fn search_images(client: &reqwest::Client, query: &str, max_results: u64) -> ToolResult {
    let mut hits: Vec<SearchHit> = Vec::new();
    let mut errors: Vec<String> = Vec::new();
    let lower = query.to_ascii_lowercase();
    let wants_anime_or_catgirl = lower.contains("catgirl")
        || lower.contains("cat girl")
        || lower.contains("neko")
        || lower.contains("anime");

    if wants_anime_or_catgirl {
        match safebooru_images(client, query, max_results).await {
            Ok(found) => hits.extend(found),
            Err(e) => errors.push(format!("safebooru: {e}")),
        }
        if (lower.contains("catgirl") || lower.contains("cat girl") || lower.contains("neko"))
            && hits.len() < max_results as usize
        {
            match nekos_best_images(client, max_results).await {
                Ok(found) => hits.extend(found),
                Err(e) => errors.push(format!("nekos.best: {e}")),
            }
        }
    }

    match wikimedia_images(client, query, max_results).await {
        Ok(found) => hits.extend(found),
        Err(e) => errors.push(format!("wikimedia: {e}")),
    }

    let mut seen = HashSet::new();
    hits.retain(|h| seen.insert(normalize_url(&h.url)));
    hits.truncate(max_results as usize);

    if hits.is_empty() {
        let mut msg = format!("No images found for '{query}'.");
        if !errors.is_empty() {
            msg.push_str(&format!(" Sources failed: {}.", errors.join("; ")));
        }
        return ToolResult::fail(msg);
    }

    let lines = hits
        .iter()
        .enumerate()
        .map(|(i, h)| {
            format!(
                "{}. {}\n   Image URL: {}\n   Markdown: ![{}]({})\n   [{}]",
                i + 1,
                h.title,
                h.url,
                h.title.replace(['[', ']'], ""),
                h.url,
                h.source
            )
        })
        .collect::<Vec<_>>()
        .join("\n\n");

    ToolResult::ok(format!("Image search: {query}\n\n{lines}"))
}

async fn wikimedia_images(
    client: &reqwest::Client,
    query: &str,
    max_results: u64,
) -> Result<Vec<SearchHit>, String> {
    let limit = max_results.clamp(1, 20).to_string();
    let url = format!(
        "https://commons.wikimedia.org/w/api.php?action=query&generator=search&gsrsearch={}&gsrnamespace=6&gsrlimit={limit}&prop=imageinfo&iiprop=url&format=json",
        percent_encode(query)
    );
    let text = get_text(client, &url).await?;
    let val: Value = serde_json::from_str(&text).map_err(|e| e.to_string())?;
    let Some(pages) = val.pointer("/query/pages").and_then(Value::as_object) else {
        return Ok(Vec::new());
    };
    let mut out = Vec::new();
    for page in pages.values() {
        let title = page["title"]
            .as_str()
            .unwrap_or("")
            .trim_start_matches("File:")
            .to_string();
        let img_url = page
            .pointer("/imageinfo/0/url")
            .and_then(Value::as_str)
            .unwrap_or("")
            .split('?')
            .next()
            .unwrap_or("")
            .to_string();
        if img_url.starts_with("https://")
            && !img_url.ends_with(".svg")
            && !img_url.ends_with(".ogv")
            && !img_url.ends_with(".webm")
        {
            out.push(SearchHit {
                title: if title.is_empty() { img_url.clone() } else { title },
                url: img_url,
                snippet: String::new(),
                source: "wikimedia",
                published: String::new(),
            });
        }
    }
    Ok(out)
}

async fn safebooru_images(
    client: &reqwest::Client,
    query: &str,
    max_results: u64,
) -> Result<Vec<SearchHit>, String> {
    let lower = query.to_ascii_lowercase();
    let tag = if lower.contains("catgirl") || lower.contains("cat girl") || lower.contains("neko") {
        "cat_ears+1girl".to_string()
    } else {
        query
            .split_whitespace()
            .filter(|w| !matches!(w.to_ascii_lowercase().as_str(), "search" | "in" | "web" | "image" | "images" | "of" | "a" | "an" | "find" | "are"))
            .take(3)
            .collect::<Vec<_>>()
            .join("+")
    };
    let limit = max_results.clamp(1, 20);
    let url = format!(
        "https://safebooru.org/index.php?page=dapi&s=post&q=index&json=1&limit={limit}&tags={tag}"
    );
    let text = get_text(client, &url).await?;
    if text.trim().is_empty() {
        return Ok(Vec::new());
    }
    let rows: Vec<Value> = serde_json::from_str(&text).map_err(|e| e.to_string())?;
    Ok(rows
        .into_iter()
        .filter_map(|row| {
            let file_url = row["file_url"].as_str().unwrap_or("").trim().to_string();
            if !file_url.starts_with("https://") {
                return None;
            }
            let tags = clean_text(row["tags"].as_str().unwrap_or("Anime illustration"), 90);
            Some(SearchHit {
                title: tags,
                url: file_url,
                snippet: String::new(),
                source: "safebooru",
                published: String::new(),
            })
        })
        .collect())
}

async fn nekos_best_images(
    client: &reqwest::Client,
    max_results: u64,
) -> Result<Vec<SearchHit>, String> {
    let amount = max_results.clamp(1, 10);
    let url = format!("https://nekos.best/api/v2/neko?amount={amount}");
    let text = get_text(client, &url).await?;
    let val: Value = serde_json::from_str(&text).map_err(|e| e.to_string())?;
    let Some(rows) = val["results"].as_array() else {
        return Ok(Vec::new());
    };
    Ok(rows
        .iter()
        .filter_map(|row| {
            let img = row["url"].as_str().unwrap_or("").trim().to_string();
            if !img.starts_with("https://") {
                return None;
            }
            let artist = row["artist_name"].as_str().unwrap_or("nekos.best");
            Some(SearchHit {
                title: format!("Neko art ({artist})"),
                url: img,
                snippet: String::new(),
                source: "nekos.best",
                published: String::new(),
            })
        })
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    const DDG_HTML: &str = r#"
<html><body>
<a rel="nofollow" class="result-link" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa">First result</a>
<td class="result-snippet">A snippet about the first result</td>
<a rel="nofollow" class="result-link" href="https://example.org/b">Second <b>result</b></a>
<td class="result-snippet">Another snippet</td>
</body></html>
"#;

    const ARXIV_XML: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2401.00001v1</id>
    <title>Attention Is All You Need, Revisited</title>
    <summary>  We revisit attention mechanisms. </summary>
    <published>2024-01-02T00:00:00Z</published>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2401.00002v1</id>
    <title>Second Paper</title>
    <summary>More text.</summary>
    <published>2024-01-03T00:00:00Z</published>
  </entry>
</feed>
"#;

    #[test]
    fn sources_resolve_aliases_and_defaults() {
        assert_eq!(resolve_sources("auto"), AUTO_SOURCES.to_vec());
        assert_eq!(resolve_sources(""), AUTO_SOURCES.to_vec());
        assert_eq!(resolve_sources("exa"), vec!["exa"]);
        assert_eq!(resolve_sources("ddg, wikipedia"), vec!["ddg", "wikipedia"]);
        assert_eq!(resolve_sources("duckduckgo"), vec!["ddg"]);
        assert_eq!(resolve_sources("wiki"), vec!["wikipedia"]);
        assert_eq!(resolve_sources("exa, exa, arxiv"), vec!["exa", "arxiv"]);
        assert!(resolve_sources("unknown").is_empty());
    }

    #[test]
    fn ddg_parser_extracts_links_and_snippets() {
        let hits = parse_ddg(DDG_HTML, 5);
        assert_eq!(hits.len(), 2);
        assert_eq!(hits[0].title, "First result");
        assert_eq!(hits[0].url, "https://example.com/a");
        assert_eq!(hits[0].snippet, "A snippet about the first result");
        assert_eq!(hits[0].source, "ddg");
        assert_eq!(hits[1].title, "Second result");
        assert_eq!(hits[1].url, "https://example.org/b");
    }

    #[test]
    fn arxiv_parser_reads_entries() {
        let hits = parse_arxiv(ARXIV_XML, 5);
        assert_eq!(hits.len(), 2);
        assert_eq!(hits[0].title, "Attention Is All You Need, Revisited");
        assert_eq!(hits[0].url, "http://arxiv.org/abs/2401.00001v1");
        assert_eq!(hits[0].snippet, "We revisit attention mechanisms.");
        assert_eq!(hits[0].source, "arxiv");
        assert!(hits[0].published.starts_with("2024-01-02"));
    }

    #[test]
    fn wikipedia_parser_reads_search_rows() {
        let value = json!({
            "query": {"search": [
                {"title": "Nvidia", "snippet": "<span class=\"searchmatch\">Nvidia</span> Corporation", "timestamp": "2024-01-02T00:00:00Z"}
            ]}
        });
        let hits = parse_wikipedia(&value, 5);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].title, "Nvidia");
        assert_eq!(hits[0].url, "https://en.wikipedia.org/wiki/Nvidia");
        assert_eq!(hits[0].snippet, "Nvidia Corporation");
        assert_eq!(hits[0].source, "wikipedia");
    }

    #[test]
    fn dedupe_orders_and_strips_fragments() {
        let hits = vec![
            SearchHit {
                title: "Exa".into(),
                url: "https://shared.test#x".into(),
                snippet: String::new(),
                source: "exa",
                published: String::new(),
            },
            SearchHit {
                title: "DDG".into(),
                url: "https://SHARED.test/".into(),
                snippet: String::new(),
                source: "ddg",
                published: String::new(),
            },
        ];
        let ordered = dedupe(hits);
        assert_eq!(ordered.len(), 1);
        assert_eq!(ordered[0].source, "exa");
    }

    #[test]
    fn html_to_text_strips_markup_and_entities() {
        assert_eq!(
            html_to_text("<p>Hello &amp;   <b>world</b></p>"),
            "Hello & world"
        );
    }

    #[test]
    fn format_hits_marks_source_and_date() {
        let hits = vec![SearchHit {
            title: "Title".into(),
            url: "https://example.test".into(),
            snippet: "Snippet".into(),
            source: "wikipedia",
            published: "2024-01-02T00:00:00Z".into(),
        }];
        let rendered = format_hits(&hits);
        assert!(rendered.starts_with("1. Title\n   https://example.test"));
        assert!(rendered.contains("[wikipedia · 2024-01-02]"));
    }
}
