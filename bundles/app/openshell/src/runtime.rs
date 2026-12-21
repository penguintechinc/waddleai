//! Minimal `penguin:core` + `penguin:tool` runtime trait for `openshell-app`.
//! Strictly enforces Foundation D21/D41/D55: zero raw DB, zero network,
//! zero host filesystem, zero PII — all operations flow through `call_tool("openshell:*", ...)`.

use serde_json::Value;
use std::collections::BTreeMap;
use std::sync::Mutex;

/// Runtime capability trait implemented by the WIT adapter on `wasm32` and by
/// [`MockAppRuntime`] in host unit tests.
pub trait AppRuntime {
    /// Invokes a granted `openshell:*` service tool via `penguin:tool`.
    fn call_tool(&self, tool_name: &str, args_json: &str) -> Result<String, String>;

    /// Returns current UTC Unix timestamp in milliseconds via `penguin:core`.
    fn now_unix_ms(&self) -> i64;

    /// Emits a PII-free structured log entry via `penguin:core`.
    fn log(&self, level: &str, message: &str, fields: &Value);

    /// Increments an OpenTelemetry counter via `penguin:core`.
    fn metric_inc(&self, name: &str, value: u64, labels: &Value);

    /// Evaluates a PostHog feature flag via `penguin:core`.
    fn get_flag(&self, flag_key: &str) -> bool;
}

/// Validates that `openshell-app` only invokes `openshell:*` tools (defense-in-depth).
pub fn call_openshell_tool(
    rt: &dyn AppRuntime,
    tool_name: &str,
    args: &Value,
) -> Result<Value, String> {
    if !tool_name.starts_with("openshell:") {
        return Err(format!(
            "openshell-app permission violation: \
             tool {tool_name:?} is outside tool.call:openshell:*"
        ));
    }
    let args_json = serde_json::to_string(args).map_err(|e| e.to_string())?;
    let raw = rt.call_tool(tool_name, &args_json)?;
    serde_json::from_str(&raw).map_err(|e| format!("invalid json from {tool_name}: {e}"))
}

/// Recorded tool invocation captured by [`MockAppRuntime`].
#[derive(Debug, Clone)]
pub struct RecordedToolCall {
    pub tool_name: String,
    pub args: Value,
}

/// Deterministic mock [`AppRuntime`] for host unit tests.
#[derive(Debug)]
pub struct MockAppRuntime {
    now_ms: i64,
    flags: BTreeMap<String, bool>,
    responses: Mutex<BTreeMap<String, Vec<Result<String, String>>>>,
    calls: Mutex<Vec<RecordedToolCall>>,
}

impl MockAppRuntime {
    /// Creates a mock runtime with `waddleai.app.openshell` enabled by default.
    pub fn new(now_ms: i64) -> Self {
        let mut flags = BTreeMap::new();
        flags.insert("waddleai.app.openshell".to_string(), true);
        Self {
            now_ms,
            flags,
            responses: Mutex::new(BTreeMap::new()),
            calls: Mutex::new(Vec::new()),
        }
    }

    /// Sets a feature flag value for testing fail-closed behavior.
    pub fn set_flag(&mut self, key: &str, enabled: bool) {
        self.flags.insert(key.to_string(), enabled);
    }

    /// Queues a canned JSON response for the next call to `tool_name`.
    pub fn push_response(&self, tool_name: &str, response: Result<Value, String>) {
        let encoded = response.map(|v| serde_json::to_string(&v).unwrap_or_else(|_| "{}".into()));
        if let Ok(mut guard) = self.responses.lock() {
            guard
                .entry(tool_name.to_string())
                .or_default()
                .push(encoded);
        }
    }

    /// Returns all recorded `call_tool` invocations in order.
    pub fn recorded_calls(&self) -> Vec<RecordedToolCall> {
        self.calls.lock().map(|g| g.clone()).unwrap_or_default()
    }
}

impl AppRuntime for MockAppRuntime {
    fn call_tool(&self, tool_name: &str, args_json: &str) -> Result<String, String> {
        let parsed: Value = serde_json::from_str(args_json).unwrap_or(Value::Null);
        if let Ok(mut guard) = self.calls.lock() {
            guard.push(RecordedToolCall {
                tool_name: tool_name.to_string(),
                args: parsed,
            });
        }
        let next = self.responses.lock().ok().and_then(|mut guard| {
            let queue = guard.get_mut(tool_name)?;
            if queue.is_empty() {
                None
            } else {
                Some(queue.remove(0))
            }
        });
        if let Some(resp) = next {
            return resp;
        }
        Ok("{\"ok\":true}".to_string())
    }

    fn now_unix_ms(&self) -> i64 {
        self.now_ms
    }

    fn log(&self, _level: &str, _message: &str, _fields: &Value) {}

    fn metric_inc(&self, _name: &str, _value: u64, _labels: &Value) {}

    fn get_flag(&self, flag_key: &str) -> bool {
        self.flags.get(flag_key).copied().unwrap_or(false)
    }
}
