//! Doc-watch and architectural rule evaluation (`doc_watch.evaluate`).
//! Fetches active rules via `aa:rule_list` and evaluates changed workspace paths
//! against watched glob patterns to flag documentation parity and blocking rules.

use crate::runtime::{call_aa_tool, AppRuntime};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// Input payload for `doc_watch.evaluate`.
#[derive(Debug, Clone, Deserialize)]
pub struct DocWatchEvalInput {
    pub changed_paths: Vec<String>,
    #[serde(default)]
    pub domain_code: Option<i16>,
}

#[derive(Debug, Clone, Deserialize)]
struct ServiceRule {
    public_id: String,
    title: String,
    #[serde(default)]
    severity_code: i16,
    #[serde(default)]
    watched_globs: Vec<String>,
    #[serde(default)]
    doc_targets: Vec<String>,
    #[serde(default)]
    blocking: bool,
}

/// Matched doc-watch / rule hit returned by `doc_watch.evaluate`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DocWatchHitDto {
    pub rule_public_id: String,
    pub rule_title: String,
    pub severity_code: i16,
    pub blocking: bool,
    pub matched_paths: Vec<String>,
    pub doc_targets: Vec<String>,
}

/// Evaluation result DTO for `doc_watch.evaluate`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DocWatchEvalResult {
    pub files_evaluated: usize,
    pub rules_checked: usize,
    pub hits: Vec<DocWatchHitDto>,
    pub has_blocking_hits: bool,
}

/// Lightweight glob matcher supporting `*` (single segment) and `**` (any depth).
pub fn glob_matches(pattern: &str, path: &str) -> bool {
    let pat = pattern.trim().trim_start_matches("./");
    let target = path.trim().trim_start_matches("./");
    if pat.is_empty() || target.is_empty() {
        return false;
    }
    if pat == "**" || pat == "*" {
        return true;
    }
    if let Some(prefix) = pat.strip_suffix("/**") {
        return target == prefix || target.starts_with(&format!("{prefix}/"));
    }
    if let Some(suffix) = pat.strip_prefix("**/") {
        return target == suffix
            || target.ends_with(&format!("/{suffix}"))
            || wildcard_match(suffix, target);
    }
    wildcard_match(pat, target)
}

fn wildcard_match(pattern: &str, text: &str) -> bool {
    let p: Vec<char> = pattern.chars().collect();
    let t: Vec<char> = text.chars().collect();
    let (mut pi, mut ti) = (0usize, 0usize);
    let (mut star_idx, mut match_idx) = (None, 0usize);

    while ti < t.len() {
        if pi < p.len() && (p[pi] == '?' || p[pi] == t[ti]) {
            pi += 1;
            ti += 1;
        } else if pi < p.len() && p[pi] == '*' {
            star_idx = Some(pi);
            match_idx = ti;
            pi += 1;
        } else if let Some(si) = star_idx {
            pi = si + 1;
            match_idx += 1;
            ti = match_idx;
        } else {
            return false;
        }
    }
    while pi < p.len() && p[pi] == '*' {
        pi += 1;
    }
    pi == p.len()
}

/// Evaluates `changed_paths` against active rules returned by `aa:rule_list`.
pub fn evaluate_doc_watches(
    rt: &dyn AppRuntime,
    input: DocWatchEvalInput,
) -> Result<Value, String> {
    let rules_resp = call_aa_tool(
        rt,
        "aa:rule_list",
        &json!({
            "domain_code": input.domain_code,
            "limit": 200,
        }),
    )?;

    let rules: Vec<ServiceRule> = rules_resp
        .get("rules")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
        .into_iter()
        .filter_map(|v| serde_json::from_value::<ServiceRule>(v).ok())
        .collect();

    let mut hits = Vec::new();
    let mut has_blocking_hits = false;

    for rule in &rules {
        let matched_paths: Vec<String> = input
            .changed_paths
            .iter()
            .filter(|path| rule.watched_globs.iter().any(|g| glob_matches(g, path)))
            .cloned()
            .collect();

        if !matched_paths.is_empty() {
            if rule.blocking {
                has_blocking_hits = true;
            }
            hits.push(DocWatchHitDto {
                rule_public_id: rule.public_id.clone(),
                rule_title: rule.title.clone(),
                severity_code: rule.severity_code,
                blocking: rule.blocking,
                matched_paths,
                doc_targets: rule.doc_targets.clone(),
            });
        }
    }

    rt.metric_inc(
        "aa_app_doc_watch_hits_total",
        hits.len() as u64,
        &json!({ "blocking": has_blocking_hits }),
    );

    let out = DocWatchEvalResult {
        files_evaluated: input.changed_paths.len(),
        rules_checked: rules.len(),
        hits,
        has_blocking_hits,
    };
    serde_json::to_value(out).map_err(|e| e.to_string())
}
