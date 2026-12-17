//! Penguin Foundation D21 `kind: app` WASM bundle for Agentic Assistant (`aa-app`).
//!
//! Orchestrates AA workflows ("the what, why, and when") strictly through
//! `tool.call:aa:*` (`penguin:tool`) and `penguin:core` — zero raw DB, zero
//! network, zero host filesystem, zero PII.

pub mod distill;
pub mod doc_watch;
pub mod hooks;
pub mod recovery;
pub mod runtime;
pub mod sidecar;

use runtime::AppRuntime;

/// Entrypoint for `hook.handle`.
pub fn hook_handle(rt: &dyn AppRuntime, event_json: &str) -> Result<String, String> {
    let event = serde_json::from_str(event_json).map_err(|e| format!("invalid event_json: {e}"))?;
    let val = hooks::handle_hook(rt, event)?;
    serde_json::to_string(&val).map_err(|e| e.to_string())
}

/// Entrypoint for `sidecar.infer_task_status`.
pub fn sidecar_infer_task_status(rt: &dyn AppRuntime, turn_json: &str) -> Result<String, String> {
    let input = serde_json::from_str(turn_json).map_err(|e| format!("invalid turn_json: {e}"))?;
    let val = sidecar::infer_task_status(rt, input)?;
    serde_json::to_string(&val).map_err(|e| e.to_string())
}

/// Entrypoint for `distill.run`.
pub fn distill_run(rt: &dyn AppRuntime, options_json: &str) -> Result<String, String> {
    let trimmed = if options_json.trim().is_empty() {
        "{}"
    } else {
        options_json
    };
    let opts = serde_json::from_str(trimmed).map_err(|e| format!("invalid options_json: {e}"))?;
    let val = distill::run_distillation(rt, opts)?;
    serde_json::to_string(&val).map_err(|e| e.to_string())
}

/// Entrypoint for `subagent.crash_recovery`.
pub fn subagent_crash_recovery(rt: &dyn AppRuntime, crash_json: &str) -> Result<String, String> {
    let input = serde_json::from_str(crash_json).map_err(|e| format!("invalid crash_json: {e}"))?;
    let val = recovery::run_crash_recovery(rt, input)?;
    serde_json::to_string(&val).map_err(|e| e.to_string())
}

/// Entrypoint for `doc_watch.evaluate`.
pub fn doc_watch_evaluate(rt: &dyn AppRuntime, eval_json: &str) -> Result<String, String> {
    let input = serde_json::from_str(eval_json).map_err(|e| format!("invalid eval_json: {e}"))?;
    let val = doc_watch::evaluate_doc_watches(rt, input)?;
    serde_json::to_string(&val).map_err(|e| e.to_string())
}

#[cfg(target_arch = "wasm32")]
mod wasm_component {
    use crate::runtime::AppRuntime;
    use serde_json::Value;

    wit_bindgen::generate!({
        world: "aa-app",
        path: "../../../wit/penguin-aa/v1/app.wit",
    });

    struct WitAppRuntime;

    impl AppRuntime for WitAppRuntime {
        fn call_tool(&self, tool_name: &str, args_json: &str) -> Result<String, String> {
            penguin::aa_app::tool::call_tool(tool_name, args_json)
        }

        fn now_unix_ms(&self) -> i64 {
            penguin::aa_app::core::now_unix_ms()
        }

        fn log(&self, level: &str, message: &str, fields: &Value) {
            let fields_json = serde_json::to_string(fields).unwrap_or_else(|_| "{}".to_string());
            penguin::aa_app::core::log(level, message, &fields_json);
        }

        fn metric_inc(&self, name: &str, value: u64, labels: &Value) {
            let labels_json = serde_json::to_string(labels).unwrap_or_else(|_| "{}".to_string());
            penguin::aa_app::core::metric_inc(name, value, &labels_json);
        }

        fn get_flag(&self, flag_key: &str) -> bool {
            penguin::aa_app::core::get_flag(flag_key)
        }
    }

    struct AaAppComponent;

    impl exports::penguin::aa_app::workflow::Guest for AaAppComponent {
        fn hook_handle(event_json: String) -> Result<String, String> {
            let rt = WitAppRuntime;
            super::hook_handle(&rt, &event_json)
        }

        fn sidecar_infer_task_status(turn_json: String) -> Result<String, String> {
            let rt = WitAppRuntime;
            super::sidecar_infer_task_status(&rt, &turn_json)
        }

        fn distill_run(options_json: String) -> Result<String, String> {
            let rt = WitAppRuntime;
            super::distill_run(&rt, &options_json)
        }

        fn subagent_crash_recovery(crash_json: String) -> Result<String, String> {
            let rt = WitAppRuntime;
            super::subagent_crash_recovery(&rt, &crash_json)
        }

        fn doc_watch_evaluate(eval_json: String) -> Result<String, String> {
            let rt = WitAppRuntime;
            super::doc_watch_evaluate(&rt, &eval_json)
        }
    }

    export!(AaAppComponent);
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::runtime::MockAppRuntime;
    use crate::sidecar::{STATUS_BLOCKED, STATUS_DONE, STATUS_IN_PROGRESS};
    use serde_json::{json, Value};

    #[test]
    fn sidecar_infers_status_and_only_calls_aa_tools() {
        let rt = MockAppRuntime::new(1_700_000_000_000);
        let res: Value = serde_json::from_str(
            &sidecar_infer_task_status(
                &rt,
                &json!({
                    "active_task_public_id": "550e8400-e29b-41d4-a716-446655440000",
                    "tool_output": "All tests passed cleanly",
                    "tests_passed": true
                })
                .to_string(),
            )
            .unwrap(),
        )
        .unwrap();

        assert_eq!(res["inferred_status_code"], STATUS_DONE);
        assert_eq!(res["applied"], true);
        let calls = rt.recorded_calls();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].tool_name, "aa:task_update");
    }

    #[test]
    fn crash_recovery_blocks_task_creates_handoff_and_saves_memory() {
        let rt = MockAppRuntime::new(1_700_000_000_000);
        rt.push_response(
            "aa:handoff_create",
            Ok(json!({ "public_id": "11111111-1111-1111-1111-111111111111" })),
        );
        rt.push_response(
            "aa:memory_save",
            Ok(json!({ "public_id": "22222222-2222-2222-2222-222222222222" })),
        );

        let res: Value = serde_json::from_str(
            &subagent_crash_recovery(
                &rt,
                &json!({
                    "subagent_role": "wasm-builder",
                    "task_public_id": "33333333-3333-3333-3333-333333333333",
                    "failure_reason": "OOM killed during link step",
                    "last_touched_paths": ["bundles/service/aa/src/lib.rs"]
                })
                .to_string(),
            )
            .unwrap(),
        )
        .unwrap();

        assert_eq!(res["task_marked_blocked"], true);
        assert_eq!(
            res["handoff_public_id"],
            "11111111-1111-1111-1111-111111111111"
        );
        assert_eq!(
            res["recovery_memory_public_id"],
            "22222222-2222-2222-2222-222222222222"
        );

        let calls = rt.recorded_calls();
        assert_eq!(calls.len(), 3);
        assert_eq!(calls[0].tool_name, "aa:task_update");
        assert_eq!(calls[0].args["status_code"], STATUS_BLOCKED);
        assert_eq!(calls[1].tool_name, "aa:handoff_create");
        assert_eq!(calls[2].tool_name, "aa:memory_save");
    }

    #[test]
    fn distillation_clusters_by_jaccard_and_persists_lessons() {
        let rt = MockAppRuntime::new(1_700_000_000_000);
        rt.push_response(
            "aa:memory_recall",
            Ok(json!({
                "items": [
                    {
                        "public_id": "aaaa",
                        "key": "wasm.build",
                        "title": "Build wasm bundles with release",
                        "content": "Always compile wasm32-wasip2 bundles with release profile and verify sha256",
                        "recall_count": 4,
                        "session_count": 2,
                        "domain_code": 3
                    },
                    {
                        "public_id": "bbbb",
                        "key": "wasm.sha",
                        "title": "Verify wasm bundles sha256",
                        "content": "Always verify wasm32-wasip2 release bundles sha256 checksums",
                        "recall_count": 5,
                        "session_count": 3,
                        "domain_code": 3
                    },
                    {
                        "public_id": "cccc",
                        "key": "low.signal",
                        "title": "Unrelated low recall",
                        "content": "Only seen once",
                        "recall_count": 1,
                        "session_count": 1,
                        "domain_code": 2
                    }
                ]
            })),
        );
        rt.push_response("aa:memory_save", Ok(json!({ "public_id": "dddd" })));

        let res: Value = serde_json::from_str(&distill_run(&rt, "{}").unwrap()).unwrap();
        assert_eq!(res["candidates_examined"], 3);
        assert_eq!(res["eligible_signals"], 2);
        assert_eq!(res["clusters_synthesized"], 1);
        assert_eq!(res["clusters"][0]["persisted_public_id"], "dddd");
    }

    #[test]
    fn doc_watch_evaluates_globs_and_flags_blocking_hits() {
        let rt = MockAppRuntime::new(1_700_000_000_000);
        rt.push_response(
            "aa:rule_list",
            Ok(json!({
                "rules": [
                    {
                        "public_id": "r-1",
                        "title": "WIT contract docs parity",
                        "severity_code": 4,
                        "watched_globs": ["wit/**"],
                        "doc_targets": ["bundles/service/aa/README.md"],
                        "blocking": true
                    }
                ]
            })),
        );

        let res: Value = serde_json::from_str(
            &doc_watch_evaluate(
                &rt,
                &json!({ "changed_paths": ["wit/penguin-aa/v1/service.wit"] }).to_string(),
            )
            .unwrap(),
        )
        .unwrap();
        assert_eq!(res["has_blocking_hits"], true);
        assert_eq!(res["hits"][0]["rule_public_id"], "r-1");
    }

    #[test]
    fn hook_handle_routes_post_tool_use_and_respects_feature_flag() {
        let mut rt = MockAppRuntime::new(1_700_000_000_000);
        rt.set_flag("waddleai.app.aa", false);
        let disabled: Value = serde_json::from_str(
            &hook_handle(&rt, &json!({ "event_type": "Stop" }).to_string()).unwrap(),
        )
        .unwrap();
        assert_eq!(disabled["handled"], false);

        rt.set_flag("waddleai.app.aa", true);
        rt.push_response("aa:rule_list", Ok(json!({ "rules": [] })));
        rt.push_response(
            "aa:task_create",
            Ok(json!({ "public_id": "44444444-4444-4444-4444-444444444444" })),
        );
        let enabled: Value = serde_json::from_str(
            &hook_handle(
                &rt,
                &json!({
                    "event_type": "PostToolUse",
                    "user_prompt": "Implement AA app bundle",
                    "changed_paths": ["bundles/app/aa/src/lib.rs"]
                })
                .to_string(),
            )
            .unwrap(),
        )
        .unwrap();
        assert_eq!(enabled["handled"], true);
        assert_eq!(
            enabled["sidecar"]["inferred_status_code"],
            STATUS_IN_PROGRESS
        );
        assert!(rt
            .recorded_calls()
            .iter()
            .all(|c| c.tool_name.starts_with("aa:")));
    }
}
