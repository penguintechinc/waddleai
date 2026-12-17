//! Subagent crash-recovery handoff workflow (`subagent.crash_recovery`).
//! When a subagent terminates unexpectedly, this workflow marks the active task
//! `Blocked`, creates a structured handoff, and records a recovery fact strictly
//! via `aa:task_update`, `aa:handoff_create`, and `aa:memory_save`.

use crate::runtime::{call_aa_tool, AppRuntime};
use crate::sidecar::STATUS_BLOCKED;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// Input payload for `subagent.crash_recovery`.
#[derive(Debug, Clone, Deserialize)]
pub struct CrashRecoveryInput {
    pub subagent_role: String,
    #[serde(default)]
    pub task_public_id: Option<String>,
    pub failure_reason: String,
    #[serde(default)]
    pub last_touched_paths: Vec<String>,
    #[serde(default)]
    pub suggested_next_steps: Vec<String>,
}

/// Result DTO for `subagent.crash_recovery`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CrashRecoveryResult {
    pub handoff_public_id: Option<String>,
    pub task_marked_blocked: bool,
    pub recovery_memory_public_id: Option<String>,
}

/// Executes subagent crash recovery purely via `aa:*` tool calls.
pub fn run_crash_recovery(rt: &dyn AppRuntime, input: CrashRecoveryInput) -> Result<Value, String> {
    let role = input.subagent_role.trim();
    if role.is_empty() {
        return Err("subagent_role must not be empty".to_string());
    }
    let reason = input.failure_reason.trim();
    if reason.is_empty() {
        return Err("failure_reason must not be empty".to_string());
    }

    let mut task_marked_blocked = false;
    if let Some(ref task_id) = input.task_public_id {
        call_aa_tool(
            rt,
            "aa:task_update",
            &json!({
                "public_id": task_id,
                "status_code": STATUS_BLOCKED,
                "touched_paths": input.last_touched_paths,
            }),
        )?;
        task_marked_blocked = true;
    }

    let mut next_steps = input.suggested_next_steps;
    if next_steps.is_empty() {
        next_steps.push(format!("Inspect failure from {role}: {reason}"));
        if !input.last_touched_paths.is_empty() {
            next_steps.push(format!(
                "Verify partial edits in: {}",
                input.last_touched_paths.join(", ")
            ));
        }
        next_steps.push("Claim handoff and resume or re-delegate task".to_string());
    }

    let summary = format!("Crash recovery for subagent '{role}': {reason}");
    let handoff = call_aa_tool(
        rt,
        "aa:handoff_create",
        &json!({
            "task_public_id": input.task_public_id,
            "summary": summary,
            "next_steps": next_steps,
        }),
    )?;
    let handoff_public_id = handoff
        .get("public_id")
        .and_then(Value::as_str)
        .map(ToString::to_string);

    let memory = call_aa_tool(
        rt,
        "aa:memory_save",
        &json!({
            "key": format!("crash_recovery.{role}"),
            "title": format!("Crash recovery note ({role})"),
            "content": format!("Subagent {role} failed with: {reason}"),
            "scope_code": 4, // Workspace
            "domain_code": 3, // TPM
        }),
    )?;
    let recovery_memory_public_id = memory
        .get("public_id")
        .and_then(Value::as_str)
        .map(ToString::to_string);

    rt.metric_inc(
        "aa_app_crash_recovery_total",
        1,
        &json!({ "role": role, "task_blocked": task_marked_blocked }),
    );

    let out = CrashRecoveryResult {
        handoff_public_id,
        task_marked_blocked,
        recovery_memory_public_id,
    };
    serde_json::to_value(out).map_err(|e| e.to_string())
}
