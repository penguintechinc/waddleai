//! Penguin Foundation D21 `kind: service` WASM bundle for Agentic Assistant (`aa-service`).
//!
//! Exports `aa:*` tools over broker-mediated typed storage, opaque UUID identity,
//! OTel telemetry, and declared `svc-gateway` LLM egress. Every tool enforces OIDC
//! scopes and returns strictly PII-free JSON (`returns_pii: false`).

pub mod dev;
pub mod ea;
pub mod enums;
pub mod pii;
pub mod storage;
pub mod tpm;

use serde_json::{json, Value};
use storage::ServiceHost;

/// Dispatches an `aa:*` service tool call through the broker-mediated [`ServiceHost`].
pub fn invoke_tool(
    host: &dyn ServiceHost,
    tool_name: &str,
    args_json: &str,
) -> Result<String, String> {
    let required_scope = required_scope_for_tool(tool_name)
        .ok_or_else(|| format!("unknown aa-service tool: {tool_name}"))?;

    let caller = host.caller();
    if !caller.has_scope(required_scope) {
        host.metric_inc(
            "aa_service_tool_denied_total",
            1,
            &json!({ "tool": tool_name, "required_scope": required_scope }),
        );
        return Err(format!(
            "forbidden: caller lacks required scope {required_scope} for {tool_name}"
        ));
    }

    let trimmed = if args_json.trim().is_empty() {
        "{}"
    } else {
        args_json
    };

    host.metric_inc(
        "aa_service_tool_calls_total",
        1,
        &json!({ "tool": tool_name }),
    );

    let result_val: Value = match tool_name {
        "aa:memory_recall" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            ea::memory_recall(host, args)?
        }
        "aa:memory_save" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            ea::memory_save(host, args)?
        }
        "aa:memory_forget" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            ea::memory_forget(host, args)?
        }
        "aa:board_list" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            tpm::board_list(host, args)?
        }
        "aa:task_list" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            tpm::task_list(host, args)?
        }
        "aa:task_create" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            tpm::task_create(host, args)?
        }
        "aa:task_update" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            tpm::task_update(host, args)?
        }
        "aa:handoff_create" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            tpm::handoff_create(host, args)?
        }
        "aa:handoff_claim" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            tpm::handoff_claim(host, args)?
        }
        "aa:graph_query" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            dev::graph_query(host, args)?
        }
        "aa:graph_scan" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            dev::graph_scan(host, args)?
        }
        "aa:rule_list" => {
            let args = serde_json::from_str(trimmed).map_err(|e| format!("invalid args: {e}"))?;
            tpm::rule_list(host, args)?
        }
        "aa:status" => status_summary(host)?,
        _ => return Err(format!("unknown aa-service tool: {tool_name}")),
    };

    host.log(
        "info",
        "aa-service tool completed",
        &json!({ "tool": tool_name, "tenant_public_id": caller.tenant_public_id }),
    );
    serde_json::to_string(&result_val).map_err(|e| format!("failed to serialize result: {e}"))
}

/// Returns the required OIDC scope for a declared `aa:*` tool.
pub fn required_scope_for_tool(tool_name: &str) -> Option<&'static str> {
    match tool_name {
        "aa:memory_recall" | "aa:board_list" | "aa:task_list" | "aa:graph_query"
        | "aa:rule_list" | "aa:status" => Some("aa:read"),
        "aa:memory_save" | "aa:memory_forget" | "aa:task_create" | "aa:task_update"
        | "aa:handoff_create" | "aa:handoff_claim" | "aa:graph_scan" => Some("aa:write"),
        _ => None,
    }
}

fn status_summary(host: &dyn ServiceHost) -> Result<Value, String> {
    let caller = host.caller();
    let memories = host.query_rows("aa_memories", &[], 1000)?.len();
    let tasks = host.query_rows("aa_tasks", &[], 1000)?.len();
    let handoffs = host.query_rows("aa_handoffs", &[], 1000)?.len();
    let graph_nodes = host.query_rows("aa_graph_nodes", &[], 1000)?.len();
    Ok(json!({
        "bundle": "aa-service",
        "version": env!("CARGO_PKG_VERSION"),
        "kind": "service",
        "tenant_public_id": caller.tenant_public_id,
        "now_unix_ms": host.now_unix_ms(),
        "counts": {
            "memories": memories,
            "tasks": tasks,
            "handoffs": handoffs,
            "graph_nodes": graph_nodes,
        },
        "returns_pii": false,
    }))
}

#[cfg(target_arch = "wasm32")]
mod wasm_component {
    use super::*;
    use crate::storage::{CallerContext, QueryFilter, ServiceHost};
    use uuid::Uuid;

    wit_bindgen::generate!({
        world: "aa-service",
        path: "../../../wit/penguin-aa/v1/service.wit",
    });

    struct WitServiceHost;

    impl ServiceHost for WitServiceHost {
        fn query_rows(
            &self,
            table: &str,
            filters: &[QueryFilter],
            limit: u32,
        ) -> Result<Vec<Value>, String> {
            let wit_filters: Vec<penguin::aa_service::storage::QueryFilter> = filters
                .iter()
                .map(|f| penguin::aa_service::storage::QueryFilter {
                    field: f.field.clone(),
                    op: f.op.clone(),
                    value_json: f.value_json.clone(),
                })
                .collect();
            let raw = penguin::aa_service::storage::query_rows(table, &wit_filters, limit)?;
            serde_json::from_str(&raw).map_err(|e| format!("invalid storage json: {e}"))
        }

        fn upsert_row(&self, table: &str, row: &Value) -> Result<Value, String> {
            let payload = serde_json::to_string(row).map_err(|e| e.to_string())?;
            let raw = penguin::aa_service::storage::upsert_row(table, &payload)?;
            serde_json::from_str(&raw).map_err(|e| format!("invalid upsert json: {e}"))
        }

        fn delete_row(&self, table: &str, public_id: Uuid) -> Result<bool, String> {
            penguin::aa_service::storage::delete_row(table, &public_id.to_string())
        }

        fn kv_get(&self, key: &str) -> Result<Option<String>, String> {
            penguin::aa_service::storage::kv_get(key)
        }

        fn kv_set(&self, key: &str, value: &str, ttl_seconds: Option<u32>) -> Result<(), String> {
            penguin::aa_service::storage::kv_set(key, value, ttl_seconds)
        }

        fn caller(&self) -> CallerContext {
            let ctx = penguin::aa_service::identity::get_caller();
            CallerContext {
                tenant_public_id: Uuid::parse_str(&ctx.tenant_public_id).unwrap_or(Uuid::nil()),
                team_public_id: ctx
                    .team_public_id
                    .as_deref()
                    .and_then(|s| Uuid::parse_str(s).ok()),
                actor_public_id: Uuid::parse_str(&ctx.actor_public_id).unwrap_or(Uuid::nil()),
                scopes: ctx.scopes,
            }
        }

        fn now_unix_ms(&self) -> i64 {
            penguin::aa_service::identity::now_unix_ms()
        }

        fn log(&self, level: &str, message: &str, fields: &Value) {
            let fields_json = serde_json::to_string(fields).unwrap_or_else(|_| "{}".to_string());
            penguin::aa_service::telemetry::log(level, message, &fields_json);
        }

        fn metric_inc(&self, name: &str, value: u64, labels: &Value) {
            let labels_json = serde_json::to_string(labels).unwrap_or_else(|_| "{}".to_string());
            penguin::aa_service::telemetry::metric_inc(name, value, &labels_json);
        }

        fn metric_observe(&self, name: &str, value: f64, labels: &Value) {
            let labels_json = serde_json::to_string(labels).unwrap_or_else(|_| "{}".to_string());
            penguin::aa_service::telemetry::metric_observe(name, value, &labels_json);
        }

        fn embed(&self, text: &str) -> Result<Vec<f32>, String> {
            penguin::aa_service::llm::embed(text)
        }
    }

    struct AaServiceComponent;

    impl exports::penguin::aa_service::tool_provider::Guest for AaServiceComponent {
        fn invoke_tool(tool_name: String, args_json: String) -> Result<String, String> {
            let host = WitServiceHost;
            super::invoke_tool(&host, &tool_name, &args_json)
        }
    }

    export!(AaServiceComponent);
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::enums::{PriorityCode, RecordStatus, TaskStatusCode};
    use crate::storage::InMemoryServiceHost;
    use serde_json::json;

    #[test]
    fn ea_memory_supersedes_contradiction_at_090_and_recalls_via_rrf() {
        let host = InMemoryServiceHost::new(1_700_000_000_000);

        let first = invoke_tool(
            &host,
            "aa:memory_save",
            &json!({
                "key": "build.tool",
                "title": "Rust build tool",
                "content": "Always run cargo test before commit",
                "embedding": [1.0, 0.0, 0.0, 0.0]
            })
            .to_string(),
        )
        .expect("first save");
        let first_val: Value = serde_json::from_str(&first).unwrap();
        let first_id = first_val["public_id"].as_str().unwrap().to_string();

        // Save contradicting content with cosine >= 0.90 on same (scope_code, key)
        let second = invoke_tool(
            &host,
            "aa:memory_save",
            &json!({
                "key": "build.tool",
                "title": "Rust build tool updated",
                "content": "Run cargo test and clippy -D warnings before commit",
                "embedding": [0.99, 0.10, 0.0, 0.0]
            })
            .to_string(),
        )
        .expect("second save");
        let second_val: Value = serde_json::from_str(&second).unwrap();
        assert_eq!(second_val["superseded_public_ids"][0], first_id);

        // Recall should only return the active (second) memory
        let recalled = invoke_tool(
            &host,
            "aa:memory_recall",
            &json!({
                "query": "cargo clippy commit",
                "query_embedding": [0.99, 0.10, 0.0, 0.0],
                "limit": 5
            })
            .to_string(),
        )
        .expect("recall");
        let recalled_val: Value = serde_json::from_str(&recalled).unwrap();
        assert_eq!(recalled_val["count"], 1);
        assert_eq!(
            recalled_val["items"][0]["public_id"],
            second_val["public_id"]
        );
        assert!(recalled_val["items"][0]["rrf_score"].as_f64().unwrap() > 0.0);

        // Forget soft-deletes
        let forgotten = invoke_tool(
            &host,
            "aa:memory_forget",
            &json!({ "public_id": second_val["public_id"] }).to_string(),
        )
        .expect("forget");
        let forgotten_val: Value = serde_json::from_str(&forgotten).unwrap();
        assert_eq!(forgotten_val["forgotten"], true);
        assert_eq!(forgotten_val["status_code"], RecordStatus::Deleted.as_i16());
    }

    #[test]
    fn tpm_kanban_5min_done_age_off_and_handoff_claim() {
        let start_ms = 1_700_000_000_000_i64;
        let host = InMemoryServiceHost::new(start_ms);

        let created = invoke_tool(
            &host,
            "aa:task_create",
            &json!({
                "title": "Ship WASM bundles",
                "description": "Contact ops@example.com for creds",
                "priority_code": PriorityCode::High.as_i16()
            })
            .to_string(),
        )
        .expect("task_create");
        let task: Value = serde_json::from_str(&created).unwrap();
        assert!(!task["description"]
            .as_str()
            .unwrap()
            .contains("ops@example.com"));
        let task_id = task["public_id"].as_str().unwrap();

        // Transition to Done at start_ms
        invoke_tool(
            &host,
            "aa:task_update",
            &json!({
                "public_id": task_id,
                "status_code": TaskStatusCode::Done.as_i16()
            })
            .to_string(),
        )
        .expect("task_update done");

        // Within 5 minutes: still visible
        host.set_now_ms(start_ms + 299_000);
        let list_before: Value =
            serde_json::from_str(&invoke_tool(&host, "aa:task_list", "{}").unwrap()).unwrap();
        assert_eq!(list_before["count"], 1);

        // Past 5 minutes: aged off by default
        host.set_now_ms(start_ms + 301_000);
        let list_after: Value =
            serde_json::from_str(&invoke_tool(&host, "aa:task_list", "{}").unwrap()).unwrap();
        assert_eq!(list_after["count"], 0);
        assert_eq!(list_after["aged_off_done_count"], 1);

        // Handoff create & claim (double claim rejected)
        let handoff: Value = serde_json::from_str(
            &invoke_tool(
                &host,
                "aa:handoff_create",
                &json!({
                    "task_public_id": task_id,
                    "summary": "Continue bundle verification",
                    "next_steps": ["Run clippy", "Verify sha256"]
                })
                .to_string(),
            )
            .unwrap(),
        )
        .unwrap();
        let handoff_id = handoff["public_id"].as_str().unwrap();
        invoke_tool(
            &host,
            "aa:handoff_claim",
            &json!({ "public_id": handoff_id }).to_string(),
        )
        .expect("first claim succeeds");
        let second_claim = invoke_tool(
            &host,
            "aa:handoff_claim",
            &json!({ "public_id": handoff_id }).to_string(),
        );
        assert!(second_claim.is_err());
    }

    #[test]
    fn dev_graph_scan_skips_unchanged_manifests_by_sha256() {
        let host = InMemoryServiceHost::new(1_700_000_000_000);
        let scan_args = json!({
            "repository": "waddleai",
            "manifests": [
                {
                    "path": "bundles/service/aa/Cargo.toml",
                    "content": "[dependencies]\nserde = \"=1.0.230\"\nsha2 = \"=0.10.9\"\n"
                }
            ]
        })
        .to_string();

        let first: Value =
            serde_json::from_str(&invoke_tool(&host, "aa:graph_scan", &scan_args).unwrap())
                .unwrap();
        assert_eq!(first["manifests_checked"], 1);
        assert_eq!(first["manifests_changed"], 1);
        assert_eq!(first["skipped_unchanged"], false);

        // Second scan with identical manifest skips DB writes via SHA-256 digest cache
        let second: Value =
            serde_json::from_str(&invoke_tool(&host, "aa:graph_scan", &scan_args).unwrap())
                .unwrap();
        assert_eq!(second["manifests_checked"], 1);
        assert_eq!(second["manifests_changed"], 0);
        assert_eq!(second["skipped_unchanged"], true);

        let queried: Value = serde_json::from_str(
            &invoke_tool(
                &host,
                "aa:graph_query",
                &json!({ "repository": "waddleai", "query": "serde" }).to_string(),
            )
            .unwrap(),
        )
        .unwrap();
        assert_eq!(queried["node_count"], 1);
    }

    #[test]
    fn enforces_oidc_scopes_and_reports_status() {
        let host = InMemoryServiceHost::new(1_700_000_000_000);
        host.set_scopes(vec!["aa:read".to_string()]);

        let denied = invoke_tool(
            &host,
            "aa:task_create",
            &json!({ "title": "Should fail" }).to_string(),
        );
        assert!(denied.is_err());

        let status: Value =
            serde_json::from_str(&invoke_tool(&host, "aa:status", "{}").unwrap()).unwrap();
        assert_eq!(status["bundle"], "aa-service");
        assert_eq!(status["returns_pii"], false);
    }
}
