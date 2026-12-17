//! Sidecar Kanban status-transition inference (`sidecar.infer_task_status`).
//! Inspects turn activity (prompt, tool output, command exit code, changed paths)
//! and applies inferred Kanban updates exclusively via `aa:task_update` / `aa:task_create`.

use crate::runtime::{call_aa_tool, AppRuntime};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// Integer `TaskStatusCode` constants matching `aa-service`.
pub const STATUS_TODO: i16 = 2;
pub const STATUS_IN_PROGRESS: i16 = 3;
pub const STATUS_BLOCKED: i16 = 4;
pub const STATUS_IN_REVIEW: i16 = 5;
pub const STATUS_DONE: i16 = 6;

/// Turn observation input for `sidecar.infer_task_status`.
#[derive(Debug, Clone, Deserialize)]
pub struct TurnStatusInput {
    #[serde(default)]
    pub active_task_public_id: Option<String>,
    #[serde(default)]
    pub board_public_id: Option<String>,
    #[serde(default)]
    pub user_prompt: String,
    #[serde(default)]
    pub tool_output: String,
    #[serde(default)]
    pub command_line: Option<String>,
    #[serde(default)]
    pub command_exit_code: Option<i32>,
    #[serde(default)]
    pub changed_paths: Vec<String>,
    #[serde(default)]
    pub tests_passed: Option<bool>,
}

/// Inference result returned by `sidecar.infer_task_status`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct InferredStatusResult {
    pub inferred_status_code: i16,
    pub reason: String,
    pub task_public_id: Option<String>,
    pub applied: bool,
}

/// Infers the appropriate Kanban `TaskStatusCode` from turn signals.
pub fn classify_turn_status(input: &TurnStatusInput) -> (i16, &'static str) {
    let lower_out = input.tool_output.to_ascii_lowercase();
    let lower_prompt = input.user_prompt.to_ascii_lowercase();

    if input.command_exit_code.is_some_and(|c| c != 0)
        || lower_out.contains("blocked by")
        || lower_out.contains("permission denied")
        || lower_out.contains("fatal:")
    {
        return (STATUS_BLOCKED, "command_or_error_blocker");
    }

    if lower_prompt.contains("open pr")
        || lower_prompt.contains("ready for review")
        || lower_out.contains("pull request created")
    {
        return (STATUS_IN_REVIEW, "review_requested");
    }

    if input.tests_passed == Some(true)
        && (lower_out.contains("all tests passed")
            || lower_out.contains("merged")
            || lower_prompt.contains("mark done"))
    {
        return (STATUS_DONE, "verified_completion");
    }

    if !input.changed_paths.is_empty()
        || input.command_line.is_some()
        || !input.tool_output.trim().is_empty()
    {
        return (STATUS_IN_PROGRESS, "active_implementation");
    }

    (STATUS_TODO, "queued_no_activity")
}

/// Runs sidecar Kanban status inference and invokes `aa:task_update` (or `aa:task_create`
/// when no task is attached yet and active work has started).
pub fn infer_task_status(rt: &dyn AppRuntime, input: TurnStatusInput) -> Result<Value, String> {
    let (status_code, reason) = classify_turn_status(&input);

    let (task_id, applied) = if let Some(ref existing_id) = input.active_task_public_id {
        let mut update_args = json!({
            "public_id": existing_id,
            "status_code": status_code,
        });
        if !input.changed_paths.is_empty() {
            update_args["touched_paths"] = json!(input.changed_paths);
        }
        call_aa_tool(rt, "aa:task_update", &update_args)?;
        (Some(existing_id.clone()), true)
    } else if status_code == STATUS_IN_PROGRESS && !input.user_prompt.trim().is_empty() {
        let title: String = input.user_prompt.trim().chars().take(100).collect();
        let created = call_aa_tool(
            rt,
            "aa:task_create",
            &json!({
                "title": title,
                "board_public_id": input.board_public_id,
                "status_code": status_code,
                "touched_paths": input.changed_paths,
            }),
        )?;
        let created_id = created
            .get("public_id")
            .and_then(Value::as_str)
            .map(ToString::to_string);
        (created_id, true)
    } else {
        (None, false)
    };

    rt.metric_inc(
        "aa_app_sidecar_status_inferred_total",
        1,
        &json!({ "status_code": status_code, "reason": reason }),
    );

    let out = InferredStatusResult {
        inferred_status_code: status_code,
        reason: reason.to_string(),
        task_public_id: task_id,
        applied,
    };
    serde_json::to_value(out).map_err(|e| e.to_string())
}
