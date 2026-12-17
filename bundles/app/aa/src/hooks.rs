//! Harness lifecycle hook router (`hook.handle`).
//! Dispatches `UserPromptSubmit`, `PostToolUse`, `Stop`, and `SubagentCrash`
//! events exclusively through `aa:*` service tools.

use crate::doc_watch::{evaluate_doc_watches, DocWatchEvalInput};
use crate::recovery::{run_crash_recovery, CrashRecoveryInput};
use crate::runtime::{call_aa_tool, AppRuntime};
use crate::sidecar::{infer_task_status, TurnStatusInput};
use serde::Deserialize;
use serde_json::{json, Value};

/// Lifecycle hook event envelope for `hook.handle`.
#[derive(Debug, Clone, Deserialize)]
pub struct HookEvent {
    pub event_type: String,
    #[serde(default)]
    pub repository: Option<String>,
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
    pub manifests: Vec<Value>,
    #[serde(default)]
    pub tests_passed: Option<bool>,
    #[serde(default)]
    pub subagent_role: Option<String>,
    #[serde(default)]
    pub failure_reason: Option<String>,
}

/// Routes a lifecycle hook event while respecting the `waddleai.app.aa` feature flag.
pub fn handle_hook(rt: &dyn AppRuntime, event: HookEvent) -> Result<Value, String> {
    if !rt.get_flag("waddleai.app.aa") {
        return Ok(json!({
            "handled": false,
            "reason": "feature_flag_disabled",
            "flag": "waddleai.app.aa",
        }));
    }

    rt.metric_inc(
        "aa_app_hooks_total",
        1,
        &json!({ "event_type": event.event_type }),
    );

    match event.event_type.as_str() {
        "UserPromptSubmit" => {
            let query = if event.user_prompt.trim().is_empty() {
                "workspace context".to_string()
            } else {
                event.user_prompt.clone()
            };
            let memories = call_aa_tool(
                rt,
                "aa:memory_recall",
                &json!({ "query": query, "limit": 5 }),
            )?;
            let tasks = call_aa_tool(rt, "aa:task_list", &json!({ "limit": 10 }))?;
            Ok(json!({
                "handled": true,
                "event_type": "UserPromptSubmit",
                "recalled_memories": memories,
                "active_tasks": tasks,
            }))
        }
        "PostToolUse" => {
            let mut doc_watch = Value::Null;
            if !event.changed_paths.is_empty() {
                doc_watch = evaluate_doc_watches(
                    rt,
                    DocWatchEvalInput {
                        changed_paths: event.changed_paths.clone(),
                        domain_code: None,
                    },
                )?;
            }

            let mut graph_scan = Value::Null;
            if let Some(ref repo) = event.repository {
                if !event.manifests.is_empty() {
                    graph_scan = call_aa_tool(
                        rt,
                        "aa:graph_scan",
                        &json!({
                            "repository": repo,
                            "manifests": event.manifests,
                        }),
                    )?;
                }
            }

            let sidecar = infer_task_status(
                rt,
                TurnStatusInput {
                    active_task_public_id: event.active_task_public_id,
                    board_public_id: event.board_public_id,
                    user_prompt: event.user_prompt,
                    tool_output: event.tool_output,
                    command_line: event.command_line,
                    command_exit_code: event.command_exit_code,
                    changed_paths: event.changed_paths,
                    tests_passed: event.tests_passed,
                },
            )?;

            Ok(json!({
                "handled": true,
                "event_type": "PostToolUse",
                "sidecar": sidecar,
                "doc_watch": doc_watch,
                "graph_scan": graph_scan,
            }))
        }
        "Stop" => {
            let sidecar = infer_task_status(
                rt,
                TurnStatusInput {
                    active_task_public_id: event.active_task_public_id,
                    board_public_id: event.board_public_id,
                    user_prompt: event.user_prompt,
                    tool_output: event.tool_output,
                    command_line: event.command_line,
                    command_exit_code: event.command_exit_code,
                    changed_paths: event.changed_paths,
                    tests_passed: event.tests_passed,
                },
            )?;
            Ok(json!({
                "handled": true,
                "event_type": "Stop",
                "sidecar": sidecar,
            }))
        }
        "SubagentCrash" => {
            let recovery = run_crash_recovery(
                rt,
                CrashRecoveryInput {
                    subagent_role: event
                        .subagent_role
                        .unwrap_or_else(|| "unknown-subagent".to_string()),
                    task_public_id: event.active_task_public_id,
                    failure_reason: event
                        .failure_reason
                        .unwrap_or_else(|| "unexpected subagent termination".to_string()),
                    last_touched_paths: event.changed_paths,
                    suggested_next_steps: Vec::new(),
                },
            )?;
            Ok(json!({
                "handled": true,
                "event_type": "SubagentCrash",
                "recovery": recovery,
            }))
        }
        other => Err(format!("unsupported hook event_type: {other}")),
    }
}
