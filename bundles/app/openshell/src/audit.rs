//! Egress audit evaluation workflow (`egress.audit_evaluate`).
//! Evaluates a target URL/domain against active `network.allow_domains`:
//! direct allow vs `openshell:safe_fetch_check` barrier vs policy deny.

use crate::preflight::FLAG_OPENSHELL_APP;
use crate::runtime::{call_openshell_tool, AppRuntime};
use serde_json::{json, Value};

const VERDICT_ALLOW_DIRECT: i16 = 1;
const VERDICT_DENY_POLICY: i16 = 3;

/// Evaluates an outbound URL/domain against the tenant's active allowlist and safe-fetch barrier.
pub fn run_egress_audit(rt: &dyn AppRuntime, input: Value) -> Result<Value, String> {
    if !rt.get_flag(FLAG_OPENSHELL_APP) {
        return Err(format!(
            "feature flag {FLAG_OPENSHELL_APP} is disabled; egress audit refused"
        ));
    }

    let url = input
        .get("url")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "url is required".to_string())?;
    let host = extract_host_from_url(url)?;

    let cfg_res = call_openshell_tool(rt, "openshell:config_get", &json!({}))?;
    let cfg = cfg_res.get("config").unwrap_or(&cfg_res);
    let allow_domains = cfg
        .get("network")
        .and_then(|n| n.get("allow_domains"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(ToOwned::to_owned)
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();

    if domain_matches_allowlist(&host, &allow_domains) {
        rt.metric_inc(
            "openshell_app_egress_eval_total",
            1,
            &json!({ "verdict": "allow_direct" }),
        );
        return Ok(json!({
            "allowed": true,
            "verdict_code": VERDICT_ALLOW_DIRECT,
            "verdict": "allow_direct",
            "barrier": "none",
            "host": host,
            "reason": "host matched network.allow_domains",
        }));
    }

    let safe_fetch_enabled = cfg
        .get("safe_fetch")
        .and_then(|s| s.get("enabled"))
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let explicit_safe_fetch = input.get("use_safe_fetch").and_then(Value::as_bool);
    let has_content = input.get("content").and_then(Value::as_str).is_some();

    let route_to_safe_fetch = match explicit_safe_fetch {
        Some(flag) => flag && safe_fetch_enabled,
        None => safe_fetch_enabled && has_content,
    };

    if !route_to_safe_fetch {
        rt.metric_inc(
            "openshell_app_egress_eval_total",
            1,
            &json!({ "verdict": "deny_policy" }),
        );
        return Ok(json!({
            "allowed": false,
            "verdict_code": VERDICT_DENY_POLICY,
            "verdict": "deny_policy",
            "barrier": "policy_deny",
            "host": host,
            "reason": "host is not in network.allow_domains",
        }));
    }

    let content = input.get("content").and_then(Value::as_str).unwrap_or("");
    let sf_res = call_openshell_tool(
        rt,
        "openshell:safe_fetch_check",
        &json!({
            "url": url,
            "content": content,
            "record_audit": true,
        }),
    )?;

    let verdict = sf_res
        .get("verdict")
        .and_then(Value::as_str)
        .unwrap_or("deny_policy");
    rt.metric_inc(
        "openshell_app_egress_eval_total",
        1,
        &json!({ "verdict": verdict }),
    );

    Ok(json!({
        "allowed": sf_res.get("allowed").and_then(Value::as_bool).unwrap_or(false),
        "verdict_code": sf_res
            .get("verdict_code")
            .cloned()
            .unwrap_or_else(|| json!(VERDICT_DENY_POLICY)),
        "verdict": verdict,
        "barrier": "safe_fetch",
        "host": host,
        "reason": sf_res.get("reason").cloned().unwrap_or_else(|| json!("")),
        "sanitized_content": sf_res.get("sanitized_content").cloned().unwrap_or_else(|| json!("")),
        "findings": sf_res.get("findings").cloned().unwrap_or_else(|| json!([])),
    }))
}

fn extract_host_from_url(url: &str) -> Result<String, String> {
    let without_scheme = match url.split_once("://") {
        Some((scheme, rest)) => {
            let lower_scheme = scheme.to_ascii_lowercase();
            if lower_scheme != "http" && lower_scheme != "https" {
                return Err(format!("unsupported URL scheme: {lower_scheme}"));
            }
            rest
        }
        None => return Err("url must include http:// or https://".to_string()),
    };
    let authority = without_scheme.split(['/', '?', '#']).next().unwrap_or("");
    if authority.is_empty() || authority.contains('@') {
        return Err("url authority is empty or contains forbidden userinfo".to_string());
    }
    let host = if let Some(rest) = authority.strip_prefix('[') {
        rest.split_once(']')
            .map(|(ip, _)| ip)
            .ok_or_else(|| "invalid IPv6 host in url".to_string())?
    } else {
        match authority.rsplit_once(':') {
            Some((h, port)) if !port.is_empty() && port.bytes().all(|b| b.is_ascii_digit()) => h,
            _ => authority,
        }
    };
    let normalized = host.trim_end_matches('.').to_ascii_lowercase();
    if normalized.is_empty() {
        return Err("url host is empty".to_string());
    }
    Ok(normalized)
}

fn domain_matches_allowlist(host: &str, patterns: &[String]) -> bool {
    patterns.iter().any(|raw| {
        let pattern = raw.trim().trim_end_matches('.').to_ascii_lowercase();
        if let Some(suffix) = pattern.strip_prefix('*') {
            return suffix.starts_with('.') && host.ends_with(suffix) && host.len() > suffix.len();
        }
        host == pattern
    })
}
