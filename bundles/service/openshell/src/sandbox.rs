//! Sandbox registration, listing, quota enforcement, and termination handlers.

use crate::config::{load_tenant_config, MAX_BIND_MOUNTS};
use crate::enums::{AgentKindCode, ComputeDriverCode, SandboxStatus};
use crate::storage::{next_public_id, QueryFilter, ServiceHost};
use serde_json::{json, Value};
use uuid::Uuid;

const TABLE_SANDBOXES: &str = "openshell_sandboxes";
const MAX_LABEL_LEN: usize = 128;

/// Handler for `openshell:sandbox_register`.
pub fn sandbox_register(host: &dyn ServiceHost, args: Value) -> Result<Value, String> {
    let (_, cfg, policy_sha256, _) = load_tenant_config(host)?;
    let max_sandboxes = cfg
        .get("max_sandboxes_per_tenant")
        .and_then(Value::as_u64)
        .unwrap_or(16) as usize;
    let max_mounts = cfg
        .get("max_bind_mounts")
        .and_then(Value::as_i64)
        .unwrap_or(MAX_BIND_MOUNTS)
        .min(MAX_BIND_MOUNTS);

    let agent_kind = parse_agent_kind(&args)?;
    let compute_driver = parse_compute_driver(&args, &cfg)?;

    let bind_mount_count = args
        .get("bind_mount_count")
        .and_then(Value::as_i64)
        .unwrap_or(0);
    if !(0..=max_mounts).contains(&bind_mount_count) {
        return Err(format!(
            "bind_mount_count must be between 0 and {max_mounts} (got {bind_mount_count})"
        ));
    }

    let existing = host.query_rows(TABLE_SANDBOXES, &[], 1024)?;
    let active_count = count_active_sandboxes(&existing);
    if active_count >= max_sandboxes {
        return Err(format!(
            "tenant sandbox quota exceeded ({active_count}/{max_sandboxes} active)"
        ));
    }

    let raw_label = args.get("label").and_then(Value::as_str).unwrap_or("");
    let label = sanitize_label(raw_label, agent_kind);

    let caller = host.caller();
    let now_ms = host.now_unix_ms();
    let public_id = next_public_id(caller.tenant_public_id, "openshell_sandbox", now_ms);

    let row = json!({
        "public_id": public_id,
        "tenant_public_id": caller.tenant_public_id,
        "team_public_id": caller.team_public_id,
        "owner_actor_public_id": caller.actor_public_id,
        "agent_kind_code": agent_kind.as_i16(),
        "compute_driver_code": compute_driver.as_i16(),
        "status_code": SandboxStatus::Active.as_i16(),
        "label": label,
        "bind_mount_count": bind_mount_count,
        "policy_sha256": policy_sha256,
        "created_at_ms": now_ms,
        "updated_at_ms": now_ms,
        "terminated_at_ms": Value::Null,
    });
    let saved = host.upsert_row(TABLE_SANDBOXES, &row)?;
    Ok(json!({ "sandbox": saved }))
}

/// Handler for `openshell:sandbox_list`.
pub fn sandbox_list(host: &dyn ServiceHost, args: Value) -> Result<Value, String> {
    let (_, cfg, _, _) = load_tenant_config(host)?;
    let max_sandboxes = cfg
        .get("max_sandboxes_per_tenant")
        .and_then(Value::as_u64)
        .unwrap_or(16);

    let mut filters: Vec<QueryFilter> = Vec::new();
    if let Some(status_raw) = args.get("status_code").and_then(Value::as_i64) {
        let code =
            i16::try_from(status_raw).map_err(|_| format!("invalid status_code: {status_raw}"))?;
        let status = SandboxStatus::from_i16(code)?;
        filters.push(QueryFilter {
            field: "status_code".to_string(),
            op: "eq".to_string(),
            value_json: status.as_i16().to_string(),
        });
    }
    if let Some(agent_raw) = args.get("agent_kind_code").and_then(Value::as_i64) {
        let code = i16::try_from(agent_raw)
            .map_err(|_| format!("invalid agent_kind_code: {agent_raw}"))?;
        let kind = AgentKindCode::from_i16(code)?;
        filters.push(QueryFilter {
            field: "agent_kind_code".to_string(),
            op: "eq".to_string(),
            value_json: kind.as_i16().to_string(),
        });
    }

    let limit = args
        .get("limit")
        .and_then(Value::as_u64)
        .unwrap_or(50)
        .clamp(1, 200) as u32;

    let all_rows = host.query_rows(TABLE_SANDBOXES, &[], 1024)?;
    let active_count = count_active_sandboxes(&all_rows);
    let rows = host.query_rows(TABLE_SANDBOXES, &filters, limit)?;
    let count = rows.len();

    Ok(json!({
        "sandboxes": rows,
        "count": count,
        "active_count": active_count,
        "max_sandboxes_per_tenant": max_sandboxes,
    }))
}

/// Handler for `openshell:sandbox_terminate`.
pub fn sandbox_terminate(host: &dyn ServiceHost, args: Value) -> Result<Value, String> {
    let raw_id = args
        .get("public_id")
        .and_then(Value::as_str)
        .ok_or_else(|| "public_id UUID is required".to_string())?;
    let target_id = Uuid::parse_str(raw_id).map_err(|e| format!("invalid public_id UUID: {e}"))?;

    let rows = host.query_rows(
        TABLE_SANDBOXES,
        &[QueryFilter {
            field: "public_id".to_string(),
            op: "eq".to_string(),
            value_json: serde_json::to_string(&target_id.to_string()).map_err(|e| e.to_string())?,
        }],
        1,
    )?;
    let Some(mut row) = rows.into_iter().next() else {
        return Err(format!("sandbox {target_id} not found"));
    };

    let now_ms = host.now_unix_ms();
    if let Some(obj) = row.as_object_mut() {
        obj.insert(
            "status_code".to_string(),
            json!(SandboxStatus::Terminated.as_i16()),
        );
        obj.insert("updated_at_ms".to_string(), json!(now_ms));
        obj.insert("terminated_at_ms".to_string(), json!(now_ms));
    }
    let saved = host.upsert_row(TABLE_SANDBOXES, &row)?;
    Ok(json!({
        "sandbox": saved,
        "terminated": true,
    }))
}

fn count_active_sandboxes(rows: &[Value]) -> usize {
    rows.iter()
        .filter(|row| {
            let code = row
                .get("status_code")
                .and_then(Value::as_i64)
                .unwrap_or_default();
            code == i64::from(SandboxStatus::Pending.as_i16())
                || code == i64::from(SandboxStatus::Active.as_i16())
                || code == i64::from(SandboxStatus::Idle.as_i16())
        })
        .count()
}

fn parse_agent_kind(args: &Value) -> Result<AgentKindCode, String> {
    if let Some(code_raw) = args.get("agent_kind_code").and_then(Value::as_i64) {
        let code =
            i16::try_from(code_raw).map_err(|_| format!("invalid agent_kind_code: {code_raw}"))?;
        return AgentKindCode::from_i16(code);
    }
    if let Some(label) = args.get("agent_kind").and_then(Value::as_str) {
        return AgentKindCode::from_label(label);
    }
    Err("agent_kind or agent_kind_code is required".to_string())
}

fn parse_compute_driver(args: &Value, cfg: &Value) -> Result<ComputeDriverCode, String> {
    if let Some(code_raw) = args.get("compute_driver_code").and_then(Value::as_i64) {
        let code = i16::try_from(code_raw)
            .map_err(|_| format!("invalid compute_driver_code: {code_raw}"))?;
        return ComputeDriverCode::from_i16(code);
    }
    let label = args
        .get("compute_driver")
        .and_then(Value::as_str)
        .or_else(|| cfg.get("compute_driver").and_then(Value::as_str))
        .unwrap_or("vm");
    ComputeDriverCode::from_label(label)
}

fn sanitize_label(raw: &str, agent_kind: AgentKindCode) -> String {
    let cleaned: String = raw
        .trim()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
        .take(MAX_LABEL_LEN)
        .collect();
    if cleaned.is_empty() {
        format!("{}-sandbox", agent_kind.as_str())
    } else {
        cleaned
    }
}
