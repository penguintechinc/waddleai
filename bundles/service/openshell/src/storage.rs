//! Broker-mediated storage, identity, telemetry, and gateway host abstraction.
//! Enables deterministic host unit tests while wiring cleanly to
//! `penguin:openshell-service@1.0.0` WIT imports on `wasm32-wasip2`.

use serde_json::Value;
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use uuid::Uuid;

/// Allowed declarative tables owned by the `openshell-service` bundle.
pub const ALLOWED_TABLES: &[&str] = &[
    "openshell_configs",
    "openshell_sandboxes",
    "openshell_policy_revisions",
    "openshell_egress_audits",
];

/// Typed query filter passed to the broker storage interface.
#[derive(Debug, Clone)]
pub struct QueryFilter {
    /// Column name on the target table.
    pub field: String,
    /// Comparison operator (`eq`, `ne`, `gte`, `lte`, `contains`).
    pub op: String,
    /// JSON-encoded comparison operand.
    pub value_json: String,
}

/// Opaque caller identity supplied by the broker (UUIDs + OIDC scopes only; zero PII).
#[derive(Debug, Clone)]
pub struct CallerContext {
    /// Tenant UUID boundary.
    pub tenant_public_id: Uuid,
    /// Optional team/OU UUID.
    pub team_public_id: Option<Uuid>,
    /// Opaque actor UUID.
    pub actor_public_id: Uuid,
    /// Granted OIDC scopes.
    pub scopes: Vec<String>,
}

impl CallerContext {
    /// Returns `true` when the caller holds the required OIDC scope, wildcard, or `openshell:admin`.
    pub fn has_scope(&self, required: &str) -> bool {
        let req_action = required.split_once(':').map(|(_, a)| a);
        let is_openshell_scope = required.starts_with("openshell:");
        self.scopes.iter().any(|s| {
            if s == required || s == "*:*" || s == "*:admin" {
                return true;
            }
            if is_openshell_scope && s == "openshell:admin" {
                return true;
            }
            if let (Some(granted_action), Some(needed_action)) = (s.strip_prefix("*:"), req_action)
            {
                return granted_action == needed_action;
            }
            false
        })
    }
}

/// Host capability trait implemented by the WIT adapter on `wasm32` and by
/// [`InMemoryServiceHost`] in host unit tests.
pub trait ServiceHost {
    /// Queries rows from a declared OpenShell table.
    fn query_rows(
        &self,
        table: &str,
        filters: &[QueryFilter],
        limit: u32,
    ) -> Result<Vec<Value>, String>;

    /// Upserts a typed JSON row into a declared OpenShell table.
    fn upsert_row(&self, table: &str, row: &Value) -> Result<Value, String>;

    /// Soft-deletes or removes a row by `public_id` UUID.
    fn delete_row(&self, table: &str, public_id: Uuid) -> Result<bool, String>;

    /// Reads a key from the bundle-scoped KV store.
    fn kv_get(&self, key: &str) -> Result<Option<String>, String>;

    /// Writes a key to the bundle-scoped KV store.
    fn kv_set(&self, key: &str, value: &str, ttl_seconds: Option<u32>) -> Result<(), String>;

    /// Returns opaque caller identity and granted OIDC scopes.
    fn caller(&self) -> CallerContext;

    /// Returns current UTC Unix timestamp in milliseconds.
    fn now_unix_ms(&self) -> i64;

    /// Emits a structured PII-free log event.
    fn log(&self, level: &str, message: &str, fields: &Value);

    /// Increments an OTel counter.
    fn metric_inc(&self, name: &str, value: u64, labels: &Value);

    /// Observes an OTel histogram value.
    fn metric_observe(&self, name: &str, value: f64, labels: &Value);

    /// Probes OpenShell gateway health via declared broker import.
    fn check_health(&self, gateway_url: &str) -> Result<String, String>;

    /// Runs optional gateway-side Policy Schema v1 validation via declared broker import.
    fn validate_policy(&self, policy_yaml: &str) -> Result<String, String>;
}

static ID_SEQ: AtomicU64 = AtomicU64::new(1);

/// Generates a deterministic, collision-free RFC 4122 v5 UUID scoped to tenant,
/// entity kind, host timestamp, and a monotonic sequence counter.
pub fn next_public_id(tenant_id: Uuid, entity_kind: &str, now_ms: i64) -> Uuid {
    let seq = ID_SEQ.fetch_add(1, Ordering::Relaxed);
    let seed = format!("{tenant_id}:{entity_kind}:{now_ms}:{seq}");
    Uuid::new_v5(&Uuid::NAMESPACE_OID, seed.as_bytes())
}

/// Validates that `table` is in the service bundle's declared schema allowlist.
pub fn validate_table_name(table: &str) -> Result<(), String> {
    if ALLOWED_TABLES.contains(&table) {
        Ok(())
    } else {
        Err(format!(
            "table {table:?} is not declared by openshell-service"
        ))
    }
}

/// Thread-safe in-memory [`ServiceHost`] implementation for unit tests.
#[derive(Debug)]
pub struct InMemoryServiceHost {
    tables: Mutex<BTreeMap<String, BTreeMap<String, Value>>>,
    kv: Mutex<BTreeMap<String, String>>,
    caller: Mutex<CallerContext>,
    now_ms: Mutex<i64>,
    metrics: Mutex<Vec<(String, u64)>>,
}

impl InMemoryServiceHost {
    /// Creates a new in-memory host with full OpenShell scopes and a fixed clock.
    pub fn new(now_ms: i64) -> Self {
        Self {
            tables: Mutex::new(BTreeMap::new()),
            kv: Mutex::new(BTreeMap::new()),
            caller: Mutex::new(CallerContext {
                tenant_public_id: Uuid::new_v5(&Uuid::NAMESPACE_OID, b"test-tenant"),
                team_public_id: Some(Uuid::new_v5(&Uuid::NAMESPACE_OID, b"test-team")),
                actor_public_id: Uuid::new_v5(&Uuid::NAMESPACE_OID, b"test-actor"),
                scopes: vec![
                    "openshell:read".to_string(),
                    "openshell:write".to_string(),
                    "openshell:admin".to_string(),
                ],
            }),
            now_ms: Mutex::new(now_ms),
            metrics: Mutex::new(Vec::new()),
        }
    }

    /// Advances or sets the mock clock in Unix milliseconds.
    pub fn set_now_ms(&self, ts: i64) {
        if let Ok(mut guard) = self.now_ms.lock() {
            *guard = ts;
        }
    }

    /// Replaces the caller scopes for authorization tests.
    pub fn set_scopes(&self, scopes: Vec<String>) {
        if let Ok(mut guard) = self.caller.lock() {
            guard.scopes = scopes;
        }
    }

    /// Returns recorded counter increments for telemetry assertions.
    pub fn recorded_metrics(&self) -> Vec<(String, u64)> {
        self.metrics.lock().map(|g| g.clone()).unwrap_or_default()
    }
}

impl ServiceHost for InMemoryServiceHost {
    fn query_rows(
        &self,
        table: &str,
        filters: &[QueryFilter],
        limit: u32,
    ) -> Result<Vec<Value>, String> {
        validate_table_name(table)?;
        let guard = self
            .tables
            .lock()
            .map_err(|_| "in-memory tables lock poisoned".to_string())?;
        let Some(rows) = guard.get(table) else {
            return Ok(Vec::new());
        };
        let mut out = Vec::new();
        for row in rows.values() {
            if matches_all_filters(row, filters)? {
                out.push(row.clone());
                if limit > 0 && out.len() >= limit as usize {
                    break;
                }
            }
        }
        Ok(out)
    }

    fn upsert_row(&self, table: &str, row: &Value) -> Result<Value, String> {
        validate_table_name(table)?;
        let public_id = row
            .get("public_id")
            .and_then(Value::as_str)
            .ok_or_else(|| "row missing string public_id".to_string())?
            .to_string();
        let mut guard = self
            .tables
            .lock()
            .map_err(|_| "in-memory tables lock poisoned".to_string())?;
        guard
            .entry(table.to_string())
            .or_default()
            .insert(public_id, row.clone());
        Ok(row.clone())
    }

    fn delete_row(&self, table: &str, public_id: Uuid) -> Result<bool, String> {
        validate_table_name(table)?;
        let mut guard = self
            .tables
            .lock()
            .map_err(|_| "in-memory tables lock poisoned".to_string())?;
        let removed = guard
            .get_mut(table)
            .and_then(|rows| rows.remove(&public_id.to_string()))
            .is_some();
        Ok(removed)
    }

    fn kv_get(&self, key: &str) -> Result<Option<String>, String> {
        let guard = self
            .kv
            .lock()
            .map_err(|_| "in-memory kv lock poisoned".to_string())?;
        Ok(guard.get(key).cloned())
    }

    fn kv_set(&self, key: &str, value: &str, _ttl_seconds: Option<u32>) -> Result<(), String> {
        let mut guard = self
            .kv
            .lock()
            .map_err(|_| "in-memory kv lock poisoned".to_string())?;
        guard.insert(key.to_string(), value.to_string());
        Ok(())
    }

    fn caller(&self) -> CallerContext {
        self.caller
            .lock()
            .map(|g| g.clone())
            .unwrap_or_else(|_| CallerContext {
                tenant_public_id: Uuid::nil(),
                team_public_id: None,
                actor_public_id: Uuid::nil(),
                scopes: Vec::new(),
            })
    }

    fn now_unix_ms(&self) -> i64 {
        self.now_ms.lock().map(|g| *g).unwrap_or(0)
    }

    fn log(&self, _level: &str, _message: &str, _fields: &Value) {}

    fn metric_inc(&self, name: &str, value: u64, _labels: &Value) {
        if let Ok(mut guard) = self.metrics.lock() {
            guard.push((name.to_string(), value));
        }
    }

    fn metric_observe(&self, _name: &str, _value: f64, _labels: &Value) {}

    fn check_health(&self, gateway_url: &str) -> Result<String, String> {
        Ok(format!(
            "{{\"reachable\":true,\"gateway_url\":\"{gateway_url}\"}}"
        ))
    }

    fn validate_policy(&self, _policy_yaml: &str) -> Result<String, String> {
        Ok("{\"valid\":true}".to_string())
    }
}

fn matches_all_filters(row: &Value, filters: &[QueryFilter]) -> Result<bool, String> {
    for f in filters {
        let expected: Value = serde_json::from_str(&f.value_json)
            .map_err(|e| format!("invalid filter value_json: {e}"))?;
        let actual = row.get(&f.field);
        let matched = match f.op.as_str() {
            "eq" => actual == Some(&expected),
            "ne" => actual != Some(&expected),
            "gte" => match (actual.and_then(Value::as_i64), expected.as_i64()) {
                (Some(a), Some(b)) => a >= b,
                _ => false,
            },
            "lte" => match (actual.and_then(Value::as_i64), expected.as_i64()) {
                (Some(a), Some(b)) => a <= b,
                _ => false,
            },
            "contains" => match (actual.and_then(Value::as_str), expected.as_str()) {
                (Some(a), Some(b)) => a.to_ascii_lowercase().contains(&b.to_ascii_lowercase()),
                _ => false,
            },
            other => return Err(format!("unsupported filter op: {other}")),
        };
        if !matched {
            return Ok(false);
        }
    }
    Ok(true)
}
