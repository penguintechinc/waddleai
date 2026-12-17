//! Memory distillation pipeline orchestration (`distill.run`).
//! Recalls candidate memories via `aa:memory_recall`, filters by recall/session thresholds,
//! clusters related signals using token-Jaccard (`>= 0.30`), and persists synthesized
//! lessons via `aa:memory_save` (unless `dry_run: true`).

use crate::runtime::{call_aa_tool, AppRuntime};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashSet;

/// Token-Jaccard clustering threshold matching AA distiller (`>= 0.30`).
pub const JACCARD_CLUSTER_THRESHOLD: f64 = 0.30;

/// Default minimum recall count for a memory to graduate into distillation.
pub const DEFAULT_MIN_RECALL: i32 = 3;

/// Default minimum distinct session count for a memory to graduate.
pub const DEFAULT_MIN_SESSIONS: i32 = 2;

/// Input options for `distill.run`.
#[derive(Debug, Clone, Deserialize)]
pub struct DistillOptions {
    #[serde(default = "default_query")]
    pub query: String,
    #[serde(default)]
    pub domain_code: Option<i16>,
    #[serde(default)]
    pub scope_code: Option<i16>,
    #[serde(default = "default_min_recall")]
    pub min_recall: i32,
    #[serde(default = "default_min_sessions")]
    pub min_sessions: i32,
    #[serde(default)]
    pub dry_run: bool,
}

fn default_query() -> String {
    "architecture convention lesson".to_string()
}

const fn default_min_recall() -> i32 {
    DEFAULT_MIN_RECALL
}

const fn default_min_sessions() -> i32 {
    DEFAULT_MIN_SESSIONS
}

#[derive(Debug, Clone, Deserialize)]
struct CandidateSignal {
    public_id: String,
    key: String,
    title: String,
    content: String,
    #[serde(default)]
    recall_count: i32,
    #[serde(default)]
    session_count: i32,
    #[serde(default = "default_domain")]
    domain_code: i16,
}

const fn default_domain() -> i16 {
    3 // TPM
}

/// Synthesized distillation cluster summary.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DistilledClusterDto {
    pub key: String,
    pub title: String,
    pub member_public_ids: Vec<String>,
    pub persisted_public_id: Option<String>,
}

/// Result DTO for `distill.run`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DistillResult {
    pub candidates_examined: usize,
    pub eligible_signals: usize,
    pub clusters_synthesized: usize,
    pub dry_run: bool,
    pub clusters: Vec<DistilledClusterDto>,
}

/// Computes token-Jaccard similarity in `[0.0, 1.0]`.
pub fn token_jaccard(a: &str, b: &str) -> f64 {
    let set_a = tokenize(a);
    let set_b = tokenize(b);
    if set_a.is_empty() || set_b.is_empty() {
        return 0.0;
    }
    let inter = set_a.intersection(&set_b).count() as f64;
    let union = set_a.union(&set_b).count() as f64;
    if union <= f64::EPSILON {
        0.0
    } else {
        inter / union
    }
}

fn tokenize(text: &str) -> HashSet<String> {
    text.split(|c: char| !c.is_alphanumeric() && c != '_' && c != '-')
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|tok| tok.len() >= 3)
        .collect()
}

/// Runs the distillation pipeline exclusively through `aa:memory_recall` and `aa:memory_save`.
pub fn run_distillation(rt: &dyn AppRuntime, options: DistillOptions) -> Result<Value, String> {
    let recall_resp = call_aa_tool(
        rt,
        "aa:memory_recall",
        &json!({
            "query": options.query,
            "domain_code": options.domain_code,
            "scope_code": options.scope_code,
            "limit": 50,
        }),
    )?;

    let raw_items = recall_resp
        .get("items")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let candidates_examined = raw_items.len();

    let eligible: Vec<CandidateSignal> = raw_items
        .into_iter()
        .filter_map(|v| serde_json::from_value::<CandidateSignal>(v).ok())
        .filter(|c| c.recall_count >= options.min_recall && c.session_count >= options.min_sessions)
        .collect();
    let eligible_signals = eligible.len();

    // Greedy single-linkage clustering by token-Jaccard >= 0.30.
    let mut visited = vec![false; eligible.len()];
    let mut clusters: Vec<DistilledClusterDto> = Vec::new();

    for i in 0..eligible.len() {
        if visited[i] {
            continue;
        }
        visited[i] = true;
        let mut group = vec![&eligible[i]];
        let seed_text = format!("{} {}", eligible[i].title, eligible[i].content);

        for j in (i + 1)..eligible.len() {
            if visited[j] {
                continue;
            }
            let cand_text = format!("{} {}", eligible[j].title, eligible[j].content);
            if token_jaccard(&seed_text, &cand_text) >= JACCARD_CLUSTER_THRESHOLD {
                visited[j] = true;
                group.push(&eligible[j]);
            }
        }

        let lead = group[0];
        let key = format!("distilled.{}", lead.key);
        let title = format!("Distilled lesson: {}", lead.title);
        let combined_content = group
            .iter()
            .map(|m| format!("- {}", m.content))
            .collect::<Vec<_>>()
            .join("\n");
        let member_ids: Vec<String> = group.iter().map(|m| m.public_id.clone()).collect();

        let persisted_public_id = if options.dry_run {
            None
        } else {
            let saved = call_aa_tool(
                rt,
                "aa:memory_save",
                &json!({
                    "key": key,
                    "title": title,
                    "content": combined_content,
                    "scope_code": 3, // Team
                    "domain_code": lead.domain_code,
                }),
            )?;
            saved
                .get("public_id")
                .and_then(Value::as_str)
                .map(ToString::to_string)
        };

        clusters.push(DistilledClusterDto {
            key,
            title,
            member_public_ids: member_ids,
            persisted_public_id,
        });
    }

    rt.metric_inc(
        "aa_app_distill_clusters_total",
        clusters.len() as u64,
        &json!({ "dry_run": options.dry_run }),
    );

    let out = DistillResult {
        candidates_examined,
        eligible_signals,
        clusters_synthesized: clusters.len(),
        dry_run: options.dry_run,
        clusters,
    };
    serde_json::to_value(out).map_err(|e| e.to_string())
}
