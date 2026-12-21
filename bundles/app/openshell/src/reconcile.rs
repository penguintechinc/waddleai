//! Policy reconciliation workflow (`policy.reconcile`).
//! Always runs `openshell:policy_lint` before `openshell:config_update` and fails loud on errors.

use crate::preflight::FLAG_OPENSHELL_APP;
use crate::runtime::{call_openshell_tool, AppRuntime};
use serde_json::{json, Value};

/// Lints a candidate Policy Schema v1 YAML document before persisting configuration changes.
pub fn run_reconcile(rt: &dyn AppRuntime, input: Value) -> Result<Value, String> {
    if !rt.get_flag(FLAG_OPENSHELL_APP) {
        return Err(format!(
            "feature flag {FLAG_OPENSHELL_APP} is disabled; policy reconcile refused"
        ));
    }

    let provided_yaml = input
        .get("policy_yaml")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty());

    let mut patch = input
        .get("patch")
        .filter(|v| v.is_object())
        .cloned()
        .unwrap_or_else(|| json!({}));

    let lint_args = match provided_yaml {
        Some(yaml) => json!({ "policy_yaml": yaml }),
        None => match patch
            .get("custom_policy_yaml")
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
        {
            Some(yaml) => json!({ "policy_yaml": yaml }),
            None => json!({}),
        },
    };

    let lint_result = call_openshell_tool(rt, "openshell:policy_lint", &lint_args)?;
    let valid = lint_result
        .get("valid")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if !valid {
        let errs = lint_result
            .get("errors")
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(Value::as_str)
                    .collect::<Vec<_>>()
                    .join("; ")
            })
            .unwrap_or_else(|| "policy lint failed".to_string());
        rt.metric_inc(
            "openshell_app_reconcile_failed_total",
            1,
            &json!({ "stage": "lint" }),
        );
        return Err(format!("policy reconcile aborted: lint failed: {errs}"));
    }

    if let (Some(yaml), Some(obj)) = (provided_yaml, patch.as_object_mut()) {
        obj.insert("custom_policy_yaml".to_string(), json!(yaml));
    }

    let updated = call_openshell_tool(rt, "openshell:config_update", &json!({ "patch": patch }))?;
    rt.metric_inc("openshell_app_reconcile_applied_total", 1, &json!({}));
    rt.log(
        "info",
        "openshell policy reconciled",
        &json!({
            "policy_sha256": updated.get("policy_sha256"),
            "now_unix_ms": rt.now_unix_ms(),
        }),
    );

    Ok(json!({
        "applied": true,
        "lint": lint_result,
        "config_update": updated,
    }))
}
