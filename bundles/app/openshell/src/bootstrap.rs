//! Client bootstrap plan workflow (`client.bootstrap_plan`).
//! Calls `openshell:client_profile` and produces a non-secret launch specification for
//! `penguind waddleai sandbox --<agent>`.

use crate::preflight::{build_display_env_plan, normalize_agent, FLAG_OPENSHELL_APP};
use crate::runtime::{call_openshell_tool, AppRuntime};
use serde_json::{json, Value};

/// Builds a non-secret `penguind` launch specification from the tenant's active profile.
pub fn run_bootstrap_plan(rt: &dyn AppRuntime, input: Value) -> Result<Value, String> {
    if !rt.get_flag(FLAG_OPENSHELL_APP) {
        return Err(format!(
            "feature flag {FLAG_OPENSHELL_APP} is disabled; bootstrap plan refused"
        ));
    }

    let agent = normalize_agent(input.get("agent").and_then(Value::as_str).unwrap_or(""))?;
    let profile = call_openshell_tool(rt, "openshell:client_profile", &json!({}))?;

    let enabled = profile
        .get("enabled")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if !enabled {
        return Err("openshell is disabled for this tenant".to_string());
    }

    let gateway_url = profile
        .get("gateway_url")
        .and_then(Value::as_str)
        .unwrap_or("");
    let spiffe_id = profile
        .get("spiffe_id")
        .and_then(Value::as_str)
        .unwrap_or("");
    if gateway_url.is_empty() || !spiffe_id.starts_with("spiffe://") {
        return Err("client profile missing valid gateway_url or spiffe_id".to_string());
    }

    let display_env = build_display_env_plan(&profile);
    let credential_mode = profile
        .get("credentials")
        .and_then(|c| c.get("mode"))
        .and_then(Value::as_str)
        .unwrap_or("proxy-inject");

    let args = vec![
        "waddleai".to_string(),
        "sandbox".to_string(),
        format!("--{agent}"),
    ];

    rt.metric_inc(
        "openshell_app_bootstrap_plan_total",
        1,
        &json!({ "agent": agent }),
    );

    Ok(json!({
        "agent": agent,
        "command": "penguind",
        "args": args,
        "gateway_url": gateway_url,
        "spiffe_id": spiffe_id,
        "compute_driver": profile.get("compute_driver").cloned().unwrap_or_else(|| json!("vm")),
        "policy_name": profile
            .get("policy_name")
            .cloned()
            .unwrap_or_else(|| json!("penguintech-agent-default")),
        "policy_sha256": profile.get("policy_sha256").cloned().unwrap_or_else(|| json!("")),
        "credential_mode": credential_mode,
        "contains_secrets": false,
        "env_set": display_env.get("env_set").cloned().unwrap_or_else(|| json!({})),
        "env_unset": display_env.get("env_unset").cloned().unwrap_or_else(|| json!([])),
        "gateway_toml": profile.get("gateway_toml").cloned().unwrap_or_else(|| json!("")),
        "agent_policy_yaml": profile.get("agent_policy_yaml").cloned().unwrap_or_else(|| json!("")),
    }))
}
