//! Shared blackboard: the only context channel between agents.
//!
//! Agents never receive each other's transcripts. They read a compact,
//! attributed digest ([`Blackboard::context`]) and publish versioned entries
//! with provenance ([`Blackboard::write`]). Conflicting claims are detected
//! structurally ([`Blackboard::detect_conflicts`]) instead of being silently
//! overwritten.

use std::collections::HashMap;

use serde_json::{json, Value};

use crate::error::HarnessError;
use crate::storage::{BlackboardEntry, Storage};

pub const ENTRY_KINDS: [&str; 8] = [
    "finding",
    "decision",
    "assumption",
    "question",
    "artifact",
    "file_ref",
    "task_result",
    "risk",
];

/// Kinds offered to an executing agent, most decision-relevant first.
const CONTEXT_ORDER: [&str; 8] = [
    "decision",
    "finding",
    "assumption",
    "risk",
    "question",
    "artifact",
    "file_ref",
    "task_result",
];

const CONTEXT_LIMIT_PER_KIND: usize = 12;
const BODY_LIMIT: usize = 700;

pub struct Blackboard<'a> {
    storage: &'a dyn Storage,
    run_id: String,
}

impl<'a> Blackboard<'a> {
    pub fn new(storage: &'a dyn Storage, run_id: impl Into<String>) -> Self {
        Self {
            storage,
            run_id: run_id.into(),
        }
    }

    pub fn run_id(&self) -> &str {
        &self.run_id
    }

    fn validate_kind(kind: &str) -> Result<(), HarnessError> {
        if ENTRY_KINDS.contains(&kind) {
            Ok(())
        } else {
            Err(HarnessError::BadRequest(format!(
                "unknown blackboard kind '{kind}' (expected one of {ENTRY_KINDS:?})"
            )))
        }
    }

    /// Append one entry. `parent_id` links a reply/correction to its source.
    pub fn write(
        &self,
        kind: &str,
        source_agent: &str,
        title: impl Into<String>,
        body: impl Into<String>,
        refs: Vec<String>,
        confidence: &str,
        parent_id: Option<i64>,
    ) -> Result<i64, HarnessError> {
        Self::validate_kind(kind)?;
        let entry = BlackboardEntry {
            id: 0,
            run_id: self.run_id.clone(),
            seq: 0,
            kind: kind.to_string(),
            source_agent: source_agent.to_string(),
            title: title.into(),
            body: body.into(),
            refs: json!(refs),
            confidence: confidence.to_string(),
            parent_id,
            created_at: crate::storage::now_millis(),
        };
        self.storage.append_blackboard(&entry)
    }

    pub fn list(&self, kind: Option<&str>) -> Result<Vec<BlackboardEntry>, HarnessError> {
        if let Some(kind) = kind {
            Self::validate_kind(kind)?;
        }
        self.storage.list_blackboard(&self.run_id, kind)
    }

    pub fn len(&self) -> Result<usize, HarnessError> {
        Ok(self.storage.list_blackboard(&self.run_id, None)?.len())
    }

    pub fn is_empty(&self) -> Result<bool, HarnessError> {
        Ok(self.len()? == 0)
    }

    /// Compact, attributed digest for an agent prompt. Never a transcript.
    pub fn context(&self) -> Result<String, HarnessError> {
        let entries = self.storage.list_blackboard(&self.run_id, None)?;
        if entries.is_empty() {
            return Ok("(blackboard is empty)\n".to_string());
        }
        let mut by_kind: HashMap<&str, Vec<&BlackboardEntry>> = HashMap::new();
        for entry in &entries {
            by_kind.entry(entry.kind.as_str()).or_default().push(entry);
        }
        let mut out = String::from("# Shared blackboard (read-only digest)\n");
        for kind in CONTEXT_ORDER {
            let Some(group) = by_kind.get(kind) else {
                continue;
            };
            out.push_str(&format!("\n## {kind}\n"));
            for entry in group.iter().rev().take(CONTEXT_LIMIT_PER_KIND) {
                let body = truncate(&entry.body, BODY_LIMIT);
                let refs = refs_summary(&entry.refs);
                out.push_str(&format!(
                    "- [{seq}] {title}: {body} (by {agent}, {confidence}){refs}\n",
                    seq = entry.id,
                    title = entry.title,
                    body = body,
                    agent = entry.source_agent,
                    confidence = entry.confidence,
                    refs = refs,
                ));
            }
            if group.len() > CONTEXT_LIMIT_PER_KIND {
                out.push_str(&format!(
                    "- … {} more {kind} entries omitted\n",
                    group.len() - CONTEXT_LIMIT_PER_KIND
                ));
            }
        }
        Ok(out)
    }

    /// Structured conflict detection over versioned entries.
    pub fn detect_conflicts(&self) -> Result<Vec<Value>, HarnessError> {
        let entries = self.storage.list_blackboard(&self.run_id, None)?;
        let mut conflicts = Vec::new();

        // Two different claims about the same file/resource.
        let mut by_resource: HashMap<String, Vec<&BlackboardEntry>> = HashMap::new();
        for entry in &entries {
            if entry.kind == "file_ref" || entry.kind == "artifact" {
                for resource in resource_keys(entry) {
                    by_resource.entry(resource).or_default().push(entry);
                }
            }
        }
        for (resource, group) in &by_resource {
            if conflicting_bodies(group) {
                conflicts.push(json!({
                    "type": "resource_conflict",
                    "resource": resource,
                    "entries": group.iter().map(|entry| entry.id).collect::<Vec<_>>(),
                    "sources": group.iter().map(|entry| entry.source_agent.clone()).collect::<Vec<_>>(),
                    "detail": "multiple agents published different content for the same resource",
                }));
            }
        }

        // Competing task results for one task id.
        let mut by_task: HashMap<String, Vec<&BlackboardEntry>> = HashMap::new();
        for entry in &entries {
            if entry.kind == "task_result" {
                by_task
                    .entry(entry.title.clone())
                    .or_default()
                    .push(entry);
            }
        }
        for (task_id, group) in &by_task {
            if conflicting_bodies(group) {
                conflicts.push(json!({
                    "type": "task_result_conflict",
                    "task_id": task_id,
                    "entries": group.iter().map(|entry| entry.id).collect::<Vec<_>>(),
                    "detail": "a task has more than one distinct recorded result",
                }));
            }
        }

        // A decision that was later replaced by a different decision.
        let mut decisions: HashMap<String, Vec<&BlackboardEntry>> = HashMap::new();
        for entry in &entries {
            if entry.kind == "decision" {
                decisions
                    .entry(entry.title.clone())
                    .or_default()
                    .push(entry);
            }
        }
        for (title, group) in &decisions {
            if conflicting_bodies(group) {
                conflicts.push(json!({
                    "type": "decision_conflict",
                    "title": title,
                    "entries": group.iter().map(|entry| entry.id).collect::<Vec<_>>(),
                    "detail": "later decisions contradict earlier ones; the newest entry wins",
                }));
            }
        }

        conflicts.sort_by(|a, b| {
            a["type"]
                .as_str()
                .unwrap_or("")
                .cmp(b["type"].as_str().unwrap_or(""))
        });
        Ok(conflicts)
    }

    /// Paths referenced by `file_ref` entries, used for lock pre-allocation.
    pub fn file_refs(&self) -> Result<Vec<String>, HarnessError> {
        let entries = self.storage.list_blackboard(&self.run_id, Some("file_ref"))?;
        let mut refs = Vec::new();
        for entry in entries {
            for value in entry.refs.as_array().cloned().unwrap_or_default() {
                if let Some(path) = value.as_str() {
                    if !path.is_empty() {
                        refs.push(path.to_string());
                    }
                }
            }
        }
        refs.sort();
        refs.dedup();
        Ok(refs)
    }
}

fn truncate(body: &str, limit: usize) -> String {
    if body.chars().count() <= limit {
        return body.to_string();
    }
    let mut out: String = body.chars().take(limit).collect();
    out.push_str("…");
    out
}

fn refs_summary(refs: &Value) -> String {
    let items: Vec<String> = refs
        .as_array()
        .cloned()
        .unwrap_or_default()
        .into_iter()
        .filter_map(|value| value.as_str().map(str::to_string))
        .collect();
    if items.is_empty() {
        String::new()
    } else {
        format!(" refs={items:?}")
    }
}

fn resource_keys(entry: &BlackboardEntry) -> Vec<String> {
    let mut keys: Vec<String> = entry
        .refs
        .as_array()
        .cloned()
        .unwrap_or_default()
        .into_iter()
        .filter_map(|value| value.as_str().map(str::to_string))
        .collect();
    if keys.is_empty() {
        keys.push(entry.title.clone());
    }
    keys
}

fn conflicting_bodies(group: &[&BlackboardEntry]) -> bool {
    if group.len() < 2 {
        return false;
    }
    let first = fingerprint(&group[0].body);
    group.iter().any(|entry| fingerprint(&entry.body) != first)
}

fn fingerprint(body: &str) -> String {
    // Small stable digest; content equality is what matters here, not crypto.
    let mut hash: u64 = 1469598103934665603;
    for byte in body.trim().as_bytes() {
        hash ^= *byte as u64;
        hash = hash.wrapping_mul(1099511628211);
    }
    format!("{hash:016x}")
}
