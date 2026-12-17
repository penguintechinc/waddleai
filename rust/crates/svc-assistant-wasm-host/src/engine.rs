//! Isolated `wasmtime` execution engine with fuel metering, epoch interruption,
//! `StoreLimits`, module digest caching, and synchronous bridge for UDS-A `HostCall` round-trips.

use std::collections::HashMap;
use std::sync::{Arc, RwLock};
use std::time::Duration;

use aa_protocol::{BundleClass, HostCall, HostResponse, InvokeStart, TraceParent};
use sha2::{Digest, Sha256};
use tokio::sync::{mpsc, oneshot};
use wasmtime::{Caller, Config, Engine, Linker, Module, Store, StoreLimits, StoreLimitsBuilder};

/// Default memory ceiling (16 MiB) when an invocation does not specify one.
pub const DEFAULT_MAX_MEMORY_BYTES: usize = 16 * 1024 * 1024;
/// Default fuel budget when an invocation specifies `0`.
pub const DEFAULT_FUEL_LIMIT: u64 = 500_000;
/// Default epoch deadline ticks before interruption.
pub const DEFAULT_EPOCH_DEADLINE: u64 = 50;

/// Error returned by the WASM execution engine.
#[derive(Debug, thiserror::Error)]
pub enum WasmHostError {
    /// Failed to initialize or compile with `wasmtime`.
    #[error("wasmtime error: {0}")]
    Wasmtime(String),
    /// Requested module digest is not registered/loaded in the host.
    #[error("module digest not loaded: {0}")]
    ModuleNotFound(String),
    /// Module bytes did not match expected SHA-256 digest.
    #[error("module digest mismatch: expected {expected}, actual {actual}")]
    DigestMismatch {
        /// Expected hex SHA-256 digest.
        expected: String,
        /// Computed hex SHA-256 digest.
        actual: String,
    },
    /// Guest execution trapped (e.g. out of fuel, memory limit exceeded, or unreachable).
    #[error("guest execution trapped: {0}")]
    Trap(String),
    /// Host call channel closed unexpectedly.
    #[error("broker host_call channel closed")]
    HostCallChannelClosed,
}

/// Request sent from the blocking `wasmtime` guest thread to the async UDS-A task.
#[derive(Debug)]
pub struct PendingHostCall {
    /// Framed `HostCall` to transmit over UDS-A to `broker`.
    pub call: HostCall,
    /// Oneshot channel delivering `HostResponse` back to the guest.
    pub reply_tx: oneshot::Sender<HostResponse>,
}

/// Result of a single WASM guest invocation.
#[derive(Debug, Clone)]
pub struct WasmExecutionResult {
    /// Guest return code (0 = success).
    pub exit_code: i32,
    /// JSON output emitted by the guest via `penguin_host::set_output` or default metadata.
    pub output: serde_json::Value,
    /// Fuel consumed during execution.
    pub fuel_consumed: u64,
}

struct GuestState {
    limits: StoreLimits,
    traceparent: TraceParent,
    next_call_id: u64,
    host_call_tx: mpsc::Sender<PendingHostCall>,
    output_json: Option<serde_json::Value>,
    last_host_responses: Vec<HostResponse>,
}

/// Thread-safe `wasmtime` engine + compiled module cache keyed by SHA-256 hex digest.
pub struct WasmHostEngine {
    engine: Engine,
    modules: RwLock<HashMap<String, Module>>,
}

impl WasmHostEngine {
    /// Creates a hardened `wasmtime` engine with fuel metering and epoch interruption enabled.
    pub fn new() -> Result<Self, WasmHostError> {
        let mut config = Config::new();
        config.consume_fuel(true);
        config.epoch_interruption(true);
        // Keep Spectre mitigations enabled (Foundation §2).
        let engine = Engine::new(&config).map_err(|e| WasmHostError::Wasmtime(e.to_string()))?;
        Ok(Self {
            engine,
            modules: RwLock::new(HashMap::new()),
        })
    }

    /// Spawns a background epoch ticker that increments the engine epoch every `interval`,
    /// ensuring runaway loops are interrupted even if fuel is high.
    pub fn spawn_epoch_ticker(self: &Arc<Self>, interval: Duration) -> tokio::task::JoinHandle<()> {
        let engine = self.engine.clone();
        tokio::spawn(async move {
            let mut ticker = tokio::time::interval(interval);
            loop {
                ticker.tick().await;
                engine.increment_epoch();
            }
        })
    }

    /// Computes the lowercase hex SHA-256 digest of WASM or WAT bytes.
    pub fn sha256_hex(bytes: &[u8]) -> String {
        let mut hasher = Sha256::new();
        hasher.update(bytes);
        hex::encode(hasher.finalize())
    }

    /// Compiles and caches a WASM/WAT module in memory, returning its SHA-256 hex digest.
    /// If `expected_digest` is provided, verifies it before compiling.
    pub fn load_module(
        &self,
        bytes: &[u8],
        expected_digest: Option<&str>,
    ) -> Result<String, WasmHostError> {
        let actual = Self::sha256_hex(bytes);
        if let Some(expected) = expected_digest {
            if !expected.eq_ignore_ascii_case(&actual) {
                return Err(WasmHostError::DigestMismatch {
                    expected: expected.to_string(),
                    actual,
                });
            }
        }
        let module =
            Module::new(&self.engine, bytes).map_err(|e| WasmHostError::Wasmtime(e.to_string()))?;
        let mut guard = self
            .modules
            .write()
            .map_err(|e| WasmHostError::Wasmtime(format!("module lock poisoned: {e}")))?;
        guard.insert(actual.clone(), module);
        Ok(actual)
    }

    /// Precompiles a WASM module into target-native serialized bytes (for AOT artifact pipelines).
    pub fn precompile_module(&self, bytes: &[u8]) -> Result<Vec<u8>, WasmHostError> {
        self.engine
            .precompile_module(bytes)
            .map_err(|e| WasmHostError::Wasmtime(e.to_string()))
    }

    /// Returns `true` if a module with `digest` is cached.
    pub fn has_module(&self, digest: &str) -> bool {
        self.modules
            .read()
            .map(|g| g.contains_key(digest))
            .unwrap_or(false)
    }

    /// Executes a loaded module for an `InvokeStart` request.
    ///
    /// Always creates a fresh `Store` with strict `StoreLimits`, fuel budget, and epoch deadline.
    /// For `BundleClass::App` (D39), the `Store` is dropped immediately on return so zero guest
    /// memory persists across invocations.
    pub fn execute_sync(
        &self,
        start: &InvokeStart,
        host_call_tx: mpsc::Sender<PendingHostCall>,
    ) -> Result<WasmExecutionResult, WasmHostError> {
        let module = {
            let guard = self
                .modules
                .read()
                .map_err(|e| WasmHostError::Wasmtime(format!("module lock poisoned: {e}")))?;
            guard
                .get(&start.module_digest_sha256)
                .cloned()
                .ok_or_else(|| WasmHostError::ModuleNotFound(start.module_digest_sha256.clone()))?
        };

        let fuel_limit = if start.fuel_limit == 0 {
            DEFAULT_FUEL_LIMIT
        } else {
            start.fuel_limit
        };
        let max_memory = if start.max_memory_bytes == 0 {
            DEFAULT_MAX_MEMORY_BYTES
        } else {
            start.max_memory_bytes
        };

        let limits = StoreLimitsBuilder::new()
            .memory_size(max_memory)
            .tables(16)
            .instances(4)
            .build();

        let state = GuestState {
            limits,
            traceparent: start.traceparent.clone(),
            next_call_id: 1,
            host_call_tx,
            output_json: None,
            last_host_responses: Vec::new(),
        };

        // Fresh Store per invocation (mandatory for Class A per D39, safe default for Class S).
        let mut store = Store::new(&self.engine, state);
        store.limiter(|s| &mut s.limits);
        store
            .set_fuel(fuel_limit)
            .map_err(|e| WasmHostError::Wasmtime(e.to_string()))?;
        store.set_epoch_deadline(DEFAULT_EPOCH_DEADLINE);

        let mut linker: Linker<GuestState> = Linker::new(&self.engine);
        Self::register_host_functions(&mut linker)?;

        let instance = linker
            .instantiate(&mut store, &module)
            .map_err(|e| WasmHostError::Trap(e.to_string()))?;

        let exit_code = if let Ok(run_fn) = instance.get_typed_func::<(), i32>(&mut store, "run") {
            run_fn
                .call(&mut store, ())
                .map_err(|e| WasmHostError::Trap(e.to_string()))?
        } else {
            return Err(WasmHostError::Trap(
                "module does not export `run() -> i32`".to_string(),
            ));
        };

        let remaining_fuel = store.get_fuel().unwrap_or(0);
        let fuel_consumed = fuel_limit.saturating_sub(remaining_fuel);
        let data = store.into_data();

        let output = data.output_json.unwrap_or_else(|| {
            serde_json::json!({
                "bundle_id": start.bundle_id.to_string(),
                "bundle_class": start.bundle_class.as_str(),
                "hook_name": start.hook_name,
                "exit_code": exit_code,
                "host_calls_completed": data.last_host_responses.len(),
                "host_responses": data.last_host_responses,
            })
        });

        // Explicitly drop Class A state (Store already consumed via into_data).
        if start.bundle_class == BundleClass::App {
            tracing::debug!(
                invocation_id = %start.invocation_id,
                "dropped fresh Class A Store after invocation"
            );
        }

        Ok(WasmExecutionResult {
            exit_code,
            output,
            fuel_consumed,
        })
    }

    fn register_host_functions(linker: &mut Linker<GuestState>) -> Result<(), WasmHostError> {
        linker
            .func_wrap(
                "penguin_host",
                "host_call",
                |mut caller: Caller<'_, GuestState>,
                 cap_ptr: i32,
                 cap_len: i32,
                 op_ptr: i32,
                 op_len: i32,
                 payload_ptr: i32,
                 payload_len: i32|
                 -> i32 {
                    let Some(mem) = caller.get_export("memory").and_then(|e| e.into_memory())
                    else {
                        return 3; // INVALID_ARGUMENT: no linear memory
                    };

                    let read_str = |ptr: i32, len: i32| -> Option<String> {
                        if ptr < 0 || len < 0 {
                            return None;
                        }
                        let start = ptr as usize;
                        let end = start.checked_add(len as usize)?;
                        let bytes = mem.data(&caller).get(start..end)?;
                        std::str::from_utf8(bytes).ok().map(str::to_string)
                    };

                    let Some(capability) = read_str(cap_ptr, cap_len) else {
                        return 3;
                    };
                    let Some(operation) = read_str(op_ptr, op_len) else {
                        return 3;
                    };
                    let payload = if payload_len > 0 {
                        let Some(raw_json) = read_str(payload_ptr, payload_len) else {
                            return 3;
                        };
                        serde_json::from_str(&raw_json).unwrap_or(serde_json::Value::Null)
                    } else {
                        serde_json::Value::Null
                    };

                    let state = caller.data_mut();
                    let call_id = state.next_call_id;
                    state.next_call_id += 1;
                    let traceparent = state.traceparent.clone();
                    let tx = state.host_call_tx.clone();

                    let (reply_tx, reply_rx) = oneshot::channel();
                    let pending = PendingHostCall {
                        call: HostCall {
                            call_id,
                            capability,
                            operation,
                            traceparent,
                            payload,
                        },
                        reply_tx,
                    };

                    if tx.blocking_send(pending).is_err() {
                        return 14; // UNAVAILABLE
                    }
                    match reply_rx.blocking_recv() {
                        Ok(resp) => {
                            let code = if resp.ok { 0 } else { resp.status_code.max(1) };
                            caller.data_mut().last_host_responses.push(resp);
                            code
                        }
                        Err(_) => 14,
                    }
                },
            )
            .map_err(|e| WasmHostError::Wasmtime(e.to_string()))?;

        linker
            .func_wrap(
                "penguin_host",
                "set_output",
                |mut caller: Caller<'_, GuestState>, ptr: i32, len: i32| -> i32 {
                    let Some(mem) = caller.get_export("memory").and_then(|e| e.into_memory())
                    else {
                        return 3;
                    };
                    if ptr < 0 || len < 0 {
                        return 3;
                    }
                    let start = ptr as usize;
                    let Some(end) = start.checked_add(len as usize) else {
                        return 3;
                    };
                    let Some(slice) = mem.data(&caller).get(start..end) else {
                        return 3;
                    };
                    match serde_json::from_slice::<serde_json::Value>(slice) {
                        Ok(val) => {
                            caller.data_mut().output_json = Some(val);
                            0
                        }
                        Err(_) => 3,
                    }
                },
            )
            .map_err(|e| WasmHostError::Wasmtime(e.to_string()))?;

        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use aa_protocol::{BundleId, TenantId};
    use uuid::Uuid;

    #[test]
    fn executes_real_wasm_module_and_tracks_fuel() {
        let engine = WasmHostEngine::new().unwrap();
        let wat = br#"(module
            (func (export "run") (result i32)
                i32.const 42
            )
        )"#;
        let digest = engine.load_module(wat, None).unwrap();
        let (tx, _rx) = mpsc::channel(4);
        let start = InvokeStart {
            invocation_id: Uuid::new_v4(),
            bundle_id: BundleId::new_v4(),
            bundle_class: BundleClass::App,
            hook_name: "test".to_string(),
            tenant_id: TenantId::new_v4(),
            team_id: None,
            api_version: "v1".to_string(),
            traceparent: TraceParent::generate(),
            module_digest_sha256: digest,
            fuel_limit: 10_000,
            max_memory_bytes: 1024 * 1024,
            payload: serde_json::json!({}),
        };

        let result = engine.execute_sync(&start, tx).unwrap();
        assert_eq!(result.exit_code, 42);
        assert!(result.fuel_consumed > 0);
    }

    #[test]
    fn enforces_fuel_exhaustion_on_infinite_loop() {
        let engine = WasmHostEngine::new().unwrap();
        let wat = br#"(module
            (func (export "run") (result i32)
                (loop $inf
                    br $inf
                )
                i32.const 0
            )
        )"#;
        let digest = engine.load_module(wat, None).unwrap();
        let (tx, _rx) = mpsc::channel(4);
        let start = InvokeStart {
            invocation_id: Uuid::new_v4(),
            bundle_id: BundleId::new_v4(),
            bundle_class: BundleClass::App,
            hook_name: "loop".to_string(),
            tenant_id: TenantId::new_v4(),
            team_id: None,
            api_version: "v1".to_string(),
            traceparent: TraceParent::generate(),
            module_digest_sha256: digest,
            fuel_limit: 500,
            max_memory_bytes: 1024 * 1024,
            payload: serde_json::json!({}),
        };

        let err = engine.execute_sync(&start, tx).unwrap_err();
        assert!(matches!(err, WasmHostError::Trap(_)));
    }

    #[test]
    fn enforces_store_memory_limit() {
        let engine = WasmHostEngine::new().unwrap();
        // Requests 32 pages = 2 MiB, while StoreLimits caps at 64 KiB (1 page).
        let wat = br#"(module
            (memory (export "memory") 32)
            (func (export "run") (result i32) i32.const 0)
        )"#;
        let digest = engine.load_module(wat, None).unwrap();
        let (tx, _rx) = mpsc::channel(4);
        let start = InvokeStart {
            invocation_id: Uuid::new_v4(),
            bundle_id: BundleId::new_v4(),
            bundle_class: BundleClass::App,
            hook_name: "oom".to_string(),
            tenant_id: TenantId::new_v4(),
            team_id: None,
            api_version: "v1".to_string(),
            traceparent: TraceParent::generate(),
            module_digest_sha256: digest,
            fuel_limit: 10_000,
            max_memory_bytes: 64 * 1024,
            payload: serde_json::json!({}),
        };

        let err = engine.execute_sync(&start, tx).unwrap_err();
        assert!(matches!(err, WasmHostError::Trap(_)));
    }
}
