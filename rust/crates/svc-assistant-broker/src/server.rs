//! UDS-C server (`native` -> `broker`), UDS-A client (`broker` -> `wasm-host`),
//! and UDS-B client (`broker` -> `native` product capabilities) with `SO_PEERCRED` verification.

use std::path::PathBuf;
use std::sync::Arc;

use aa_protocol::uds::{read_frame, verify_peer_uid, write_frame};
use aa_protocol::{
    validate_api_version, BrokerInvokeRequest, BrokerInvokeResponse, BundleClass, HostCall,
    HostResponse, InvokeStart, MemoryKind, NativeCapabilityRequest, NativeCapabilityResponse,
    PriorityCode, ScopeCode, TenantId, UdsFrame, WorkspaceId,
};
use tokio::net::{UnixListener, UnixStream};
use uuid::Uuid;

use crate::bundle::BundleVerifier;
use crate::grants::GrantCache;
use crate::store::AssistantStore;

/// Configuration for [`BrokerServer`].
#[derive(Debug, Clone)]
pub struct BrokerConfig {
    /// UDS-C socket path where `broker` listens for `native` invocations.
    pub uds_c_socket: PathBuf,
    /// UDS-A socket path for Class S (service) bundles on `wasm-host`.
    pub uds_a_class_s_socket: PathBuf,
    /// UDS-A socket path for Class A (app) bundles on `wasm-host`.
    pub uds_a_class_a_socket: PathBuf,
    /// Optional UDS-B socket path where `native` listens for product capability callbacks.
    pub uds_b_native_socket: Option<PathBuf>,
    /// Allowed peer UIDs for UDS-C (`native` container UID).
    pub allowed_native_uids: Vec<u32>,
    /// Allowed peer UIDs for UDS-A Class S (`wasm-host` Class S UID).
    pub allowed_wasm_class_s_uids: Vec<u32>,
    /// Allowed peer UIDs for UDS-A Class A (`wasm-host` Class A UID).
    pub allowed_wasm_class_a_uids: Vec<u32>,
    /// Signing secret/token label for UDS-B native call context proofs.
    pub native_call_context_secret: String,
}

/// Core Foundation Container 2 (`broker`) mediating all authorization, storage, and WASM calls.
pub struct BrokerServer {
    config: BrokerConfig,
    grants: Arc<GrantCache>,
    verifier: Arc<BundleVerifier>,
    store: Arc<dyn AssistantStore>,
}

impl BrokerServer {
    /// Creates a new [`BrokerServer`].
    pub fn new(
        config: BrokerConfig,
        grants: Arc<GrantCache>,
        verifier: Arc<BundleVerifier>,
        store: Arc<dyn AssistantStore>,
    ) -> Self {
        Self {
            config,
            grants,
            verifier,
            store,
        }
    }

    /// Runs the UDS-C listener accepting `BrokerInvokeRequest` frames from `native`.
    pub async fn run(self: Arc<Self>) -> std::io::Result<()> {
        if let Some(parent) = self.config.uds_c_socket.parent() {
            tokio::fs::create_dir_all(parent).await?;
        }
        if self.config.uds_c_socket.exists() {
            let _ = tokio::fs::remove_file(&self.config.uds_c_socket).await;
        }
        let listener = UnixListener::bind(&self.config.uds_c_socket)?;
        tracing::info!(
            socket = %self.config.uds_c_socket.display(),
            "broker listening on UDS-C"
        );

        loop {
            let (stream, _addr) = listener.accept().await?;
            let srv = Arc::clone(&self);
            tokio::spawn(async move {
                if let Err(err) = srv.handle_uds_c_connection(stream).await {
                    tracing::warn!(error = %err, "UDS-C connection error");
                }
            });
        }
    }

    async fn handle_uds_c_connection(&self, mut stream: UnixStream) -> Result<(), String> {
        verify_peer_uid(&stream, &self.config.allowed_native_uids)
            .map_err(|e| format!("UDS-C peer check failed: {e}"))?;

        let req: BrokerInvokeRequest = read_frame(&mut stream)
            .await
            .map_err(|e| format!("read BrokerInvokeRequest: {e}"))?;

        let resp = self.process_invoke(req).await;
        write_frame(&mut stream, &resp)
            .await
            .map_err(|e| format!("write BrokerInvokeResponse: {e}"))?;
        Ok(())
    }

    /// Authorizes and dispatches a single [`BrokerInvokeRequest`].
    pub async fn process_invoke(&self, req: BrokerInvokeRequest) -> BrokerInvokeResponse {
        if let Err(msg) = validate_api_version(&req.api_version) {
            return BrokerInvokeResponse {
                request_id: req.request_id,
                ok: false,
                status_code: 3, // INVALID_ARGUMENT
                payload: serde_json::Value::Null,
                error_message: Some(msg),
            };
        }

        // 1. PostHog flag gate (default OFF -> fail closed).
        if let Err(err) = self
            .verifier
            .check_flag_gate(req.tenant_id, req.bundle_class)
        {
            return BrokerInvokeResponse {
                request_id: req.request_id,
                ok: false,
                status_code: 7, // PERMISSION_DENIED
                payload: serde_json::Value::Null,
                error_message: Some(err.to_string()),
            };
        }

        // 2. Grant cache authorization (seeded + lazy-loaded + generation-guarded).
        let grant = match self
            .grants
            .authorize(
                req.tenant_id,
                req.bundle_id,
                req.bundle_class,
                &req.required_scope,
            )
            .await
        {
            Ok(g) => g,
            Err(err) => {
                return BrokerInvokeResponse {
                    request_id: req.request_id,
                    ok: false,
                    status_code: 7, // PERMISSION_DENIED
                    payload: serde_json::Value::Null,
                    error_message: Some(err.to_string()),
                };
            }
        };

        // 3. Direct broker-mediated storage operations (e.g. `store:put_memory`, `store:search_memories`).
        if let Some(op) = req.hook_name.strip_prefix("store:") {
            let call = HostCall {
                call_id: 1,
                capability: "storage".to_string(),
                operation: op.to_string(),
                traceparent: req.traceparent.clone(),
                payload: req.payload.clone(),
            };
            let host_resp = self.handle_host_call(req.tenant_id, call).await;
            return BrokerInvokeResponse {
                request_id: req.request_id,
                ok: host_resp.ok,
                status_code: host_resp.status_code,
                payload: host_resp.payload,
                error_message: host_resp.error_message,
            };
        }

        // 4. Dial `wasm-host` over the class-separated UDS-A socket and verify SO_PEERCRED.
        self.invoke_wasm_host(&req, &grant.module_digest_sha256)
            .await
    }

    async fn invoke_wasm_host(
        &self,
        req: &BrokerInvokeRequest,
        module_digest_sha256: &str,
    ) -> BrokerInvokeResponse {
        let (socket_path, allowed_uids) = match req.bundle_class {
            BundleClass::Service => (
                &self.config.uds_a_class_s_socket,
                &self.config.allowed_wasm_class_s_uids,
            ),
            BundleClass::App => (
                &self.config.uds_a_class_a_socket,
                &self.config.allowed_wasm_class_a_uids,
            ),
        };

        let mut stream = match UnixStream::connect(socket_path).await {
            Ok(s) => s,
            Err(err) => {
                return BrokerInvokeResponse {
                    request_id: req.request_id,
                    ok: false,
                    status_code: 14, // UNAVAILABLE
                    payload: serde_json::Value::Null,
                    error_message: Some(format!("failed to dial wasm-host UDS-A: {err}")),
                };
            }
        };

        if let Err(err) = verify_peer_uid(&stream, allowed_uids) {
            return BrokerInvokeResponse {
                request_id: req.request_id,
                ok: false,
                status_code: 7, // PERMISSION_DENIED
                payload: serde_json::Value::Null,
                error_message: Some(format!("wasm-host UDS-A peer check failed: {err}")),
            };
        }

        let start = UdsFrame::InvokeStart(InvokeStart {
            invocation_id: req.request_id,
            bundle_id: req.bundle_id,
            bundle_class: req.bundle_class,
            hook_name: req.hook_name.clone(),
            tenant_id: req.tenant_id,
            team_id: req.team_id,
            api_version: req.api_version.clone(),
            traceparent: req.traceparent.clone(),
            module_digest_sha256: module_digest_sha256.to_string(),
            fuel_limit: 500_000,
            max_memory_bytes: 16 * 1024 * 1024,
            payload: req.payload.clone(),
        });

        if let Err(err) = write_frame(&mut stream, &start).await {
            return BrokerInvokeResponse {
                request_id: req.request_id,
                ok: false,
                status_code: 14,
                payload: serde_json::Value::Null,
                error_message: Some(format!("write InvokeStart failed: {err}")),
            };
        }

        loop {
            let frame: UdsFrame = match read_frame(&mut stream).await {
                Ok(f) => f,
                Err(err) => {
                    return BrokerInvokeResponse {
                        request_id: req.request_id,
                        ok: false,
                        status_code: 14,
                        payload: serde_json::Value::Null,
                        error_message: Some(format!("read UDS-A frame failed: {err}")),
                    };
                }
            };

            match frame {
                UdsFrame::HostCall(call) => {
                    let resp = self.handle_host_call(req.tenant_id, call).await;
                    if let Err(err) = write_frame(&mut stream, &UdsFrame::HostResponse(resp)).await
                    {
                        return BrokerInvokeResponse {
                            request_id: req.request_id,
                            ok: false,
                            status_code: 14,
                            payload: serde_json::Value::Null,
                            error_message: Some(format!("write HostResponse failed: {err}")),
                        };
                    }
                }
                UdsFrame::InvokeEnd(end) => {
                    return BrokerInvokeResponse {
                        request_id: req.request_id,
                        ok: end.ok,
                        status_code: if end.ok { 0 } else { 13 },
                        payload: end.output,
                        error_message: end.error_message,
                    };
                }
                other => {
                    return BrokerInvokeResponse {
                        request_id: req.request_id,
                        ok: false,
                        status_code: 13,
                        payload: serde_json::Value::Null,
                        error_message: Some(format!("unexpected UDS-A frame: {other:?}")),
                    };
                }
            }
        }
    }

    async fn handle_host_call(&self, tenant_id: TenantId, call: HostCall) -> HostResponse {
        match call.capability.as_str() {
            "storage" => self.dispatch_storage_call(tenant_id, call).await,
            "native" => self.dispatch_native_capability(tenant_id, call).await,
            other => HostResponse {
                call_id: call.call_id,
                ok: false,
                status_code: 7,
                payload: serde_json::Value::Null,
                error_message: Some(format!("unsupported host capability: {other}")),
            },
        }
    }

    async fn dispatch_storage_call(&self, tenant_id: TenantId, call: HostCall) -> HostResponse {
        let ws = call
            .payload
            .get("workspace_id")
            .and_then(|v| v.as_str())
            .and_then(|s| WorkspaceId::parse(s).ok())
            .unwrap_or_else(WorkspaceId::new_v4);

        match call.operation.as_str() {
            "ping" => HostResponse {
                call_id: call.call_id,
                ok: true,
                status_code: 0,
                payload: serde_json::json!({ "pong": true, "tenant_id": tenant_id.to_string() }),
                error_message: None,
            },
            "put_memory" => {
                let title = call
                    .payload
                    .get("title")
                    .and_then(|v| v.as_str())
                    .unwrap_or("Untitled")
                    .to_string();
                let content = call
                    .payload
                    .get("content")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                match self
                    .store
                    .put_memory(
                        tenant_id,
                        ws,
                        MemoryKind::Fact,
                        ScopeCode::Workspace,
                        title,
                        content,
                        vec![],
                        None,
                    )
                    .await
                {
                    Ok(mem) => HostResponse {
                        call_id: call.call_id,
                        ok: true,
                        status_code: 0,
                        payload: serde_json::to_value(mem).unwrap_or(serde_json::Value::Null),
                        error_message: None,
                    },
                    Err(err) => HostResponse {
                        call_id: call.call_id,
                        ok: false,
                        status_code: 13,
                        payload: serde_json::Value::Null,
                        error_message: Some(err.to_string()),
                    },
                }
            }
            "search_memories" => {
                let query = call
                    .payload
                    .get("query")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                let limit = call
                    .payload
                    .get("limit")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(10) as usize;
                match self
                    .store
                    .search_memories(tenant_id, query, None, limit)
                    .await
                {
                    Ok(mems) => HostResponse {
                        call_id: call.call_id,
                        ok: true,
                        status_code: 0,
                        payload: serde_json::json!({ "memories": mems }),
                        error_message: None,
                    },
                    Err(err) => HostResponse {
                        call_id: call.call_id,
                        ok: false,
                        status_code: 13,
                        payload: serde_json::Value::Null,
                        error_message: Some(err.to_string()),
                    },
                }
            }
            "create_task" => {
                let title = call
                    .payload
                    .get("title")
                    .and_then(|v| v.as_str())
                    .unwrap_or("Task")
                    .to_string();
                let desc = call
                    .payload
                    .get("description")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                match self
                    .store
                    .create_task(
                        tenant_id,
                        ws,
                        None,
                        title,
                        desc,
                        PriorityCode::Medium,
                        vec![],
                    )
                    .await
                {
                    Ok(task) => HostResponse {
                        call_id: call.call_id,
                        ok: true,
                        status_code: 0,
                        payload: serde_json::to_value(task).unwrap_or(serde_json::Value::Null),
                        error_message: None,
                    },
                    Err(err) => HostResponse {
                        call_id: call.call_id,
                        ok: false,
                        status_code: 13,
                        payload: serde_json::Value::Null,
                        error_message: Some(err.to_string()),
                    },
                }
            }
            "list_tasks" => {
                let now = chrono::Utc::now().timestamp_millis();
                match self.store.list_tasks(tenant_id, now, false).await {
                    Ok(tasks) => HostResponse {
                        call_id: call.call_id,
                        ok: true,
                        status_code: 0,
                        payload: serde_json::json!({ "tasks": tasks }),
                        error_message: None,
                    },
                    Err(err) => HostResponse {
                        call_id: call.call_id,
                        ok: false,
                        status_code: 13,
                        payload: serde_json::Value::Null,
                        error_message: Some(err.to_string()),
                    },
                }
            }
            other => HostResponse {
                call_id: call.call_id,
                ok: false,
                status_code: 3,
                payload: serde_json::Value::Null,
                error_message: Some(format!("unknown storage operation: {other}")),
            },
        }
    }

    async fn dispatch_native_capability(
        &self,
        tenant_id: TenantId,
        call: HostCall,
    ) -> HostResponse {
        let Some(uds_b_path) = &self.config.uds_b_native_socket else {
            return HostResponse {
                call_id: call.call_id,
                ok: false,
                status_code: 14,
                payload: serde_json::Value::Null,
                error_message: Some("UDS-B native socket not configured".to_string()),
            };
        };

        let mut stream = match UnixStream::connect(uds_b_path).await {
            Ok(s) => s,
            Err(err) => {
                return HostResponse {
                    call_id: call.call_id,
                    ok: false,
                    status_code: 14,
                    payload: serde_json::Value::Null,
                    error_message: Some(format!("dial UDS-B failed: {err}")),
                };
            }
        };

        if let Err(err) = verify_peer_uid(&stream, &self.config.allowed_native_uids) {
            return HostResponse {
                call_id: call.call_id,
                ok: false,
                status_code: 7,
                payload: serde_json::Value::Null,
                error_message: Some(format!("UDS-B peer check failed: {err}")),
            };
        }

        let call_uuid = Uuid::new_v4();
        let token = format!(
            "penguin-native-call+v1:{}:{}:{}",
            tenant_id, call_uuid, self.config.native_call_context_secret
        );
        let req = NativeCapabilityRequest {
            call_id: call_uuid,
            tenant_id,
            call_context_token: token,
            operation: call.operation,
            traceparent: call.traceparent,
            payload: call.payload,
        };

        if let Err(err) = write_frame(&mut stream, &req).await {
            return HostResponse {
                call_id: call.call_id,
                ok: false,
                status_code: 14,
                payload: serde_json::Value::Null,
                error_message: Some(format!("write UDS-B request failed: {err}")),
            };
        }

        match read_frame::<_, NativeCapabilityResponse>(&mut stream).await {
            Ok(resp) => HostResponse {
                call_id: call.call_id,
                ok: resp.ok,
                status_code: if resp.ok { 0 } else { 7 },
                payload: resp.payload,
                error_message: resp.error_message,
            },
            Err(err) => HostResponse {
                call_id: call.call_id,
                ok: false,
                status_code: 14,
                payload: serde_json::Value::Null,
                error_message: Some(format!("read UDS-B response failed: {err}")),
            },
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::grants::{EmptyGrantSource, GrantRecord};
    use crate::store::InMemoryAssistantStore;
    use aa_protocol::uds::current_effective_uid;
    use aa_protocol::{BundleId, FlagEvaluator, TraceParent, FLAG_SERVICE_AA};
    use std::collections::HashMap;
    use svc_assistant_wasm_host::{WasmHostEngine, WasmHostServer};

    #[tokio::test]
    async fn end_to_end_uds_c_broker_to_uds_a_wasm_host_with_grant_enforcement() {
        let dir = tempfile::tempdir().unwrap();
        let uds_c = dir.path().join("uds-c/broker.sock");
        let uds_a_s = dir.path().join("uds-a/class-s.sock");
        let uds_a_a = dir.path().join("uds-a/class-a.sock");
        let uid = current_effective_uid();

        // 1. Start real wasm-host with a real WAT module that makes a storage host_call.
        let engine = Arc::new(WasmHostEngine::new().unwrap());
        let wat = br#"(module
            (import "penguin_host" "host_call" (func $host_call (param i32 i32 i32 i32 i32 i32) (result i32)))
            (memory (export "memory") 1)
            (data (i32.const 0) "storage")
            (data (i32.const 16) "ping")
            (data (i32.const 32) "{}")
            (func (export "run") (result i32)
                (call $host_call
                    (i32.const 0) (i32.const 7)
                    (i32.const 16) (i32.const 4)
                    (i32.const 32) (i32.const 2)
                )
            )
        )"#;
        let digest = engine.load_module(wat, None).unwrap();

        let uds_a_s_clone = uds_a_s.clone();
        let eng_clone = Arc::clone(&engine);
        let wasm_task = tokio::spawn(async move {
            let _ = WasmHostServer::serve_class_socket(
                uds_a_s_clone,
                BundleClass::Service,
                vec![uid],
                eng_clone,
            )
            .await;
        });

        // 2. Start broker with seeded grant + flag evaluator.
        let tenant = TenantId::new_v4();
        let bundle = BundleId::new_v4();
        let grants = Arc::new(GrantCache::new(Arc::new(EmptyGrantSource)));
        grants.seed_grants(vec![GrantRecord {
            tenant_id: tenant,
            bundle_id: bundle,
            bundle_class: BundleClass::Service,
            module_digest_sha256: digest,
            scopes: vec!["assistant:read".to_string()],
            expires_at_unix_ms: chrono::Utc::now().timestamp_millis() + 60_000,
            revoked: false,
        }]);

        let flags = Arc::new(FlagEvaluator::new());
        let verifier = Arc::new(BundleVerifier::new(HashMap::new(), Arc::clone(&flags)));
        let store = Arc::new(InMemoryAssistantStore::new());

        let broker = Arc::new(BrokerServer::new(
            BrokerConfig {
                uds_c_socket: uds_c.clone(),
                uds_a_class_s_socket: uds_a_s.clone(),
                uds_a_class_a_socket: uds_a_a,
                uds_b_native_socket: None,
                allowed_native_uids: vec![uid],
                allowed_wasm_class_s_uids: vec![uid],
                allowed_wasm_class_a_uids: vec![uid],
                native_call_context_secret: "test-secret".to_string(),
            },
            grants,
            verifier,
            store,
        ));

        let broker_clone = Arc::clone(&broker);
        let broker_task = tokio::spawn(async move {
            let _ = broker_clone.run().await;
        });

        for _ in 0..30 {
            if uds_c.exists() && uds_a_s.exists() {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }

        // Case A: PostHog flag OFF -> fails closed (status_code 7 = PERMISSION_DENIED).
        let req_denied = BrokerInvokeRequest {
            request_id: Uuid::new_v4(),
            api_version: "v1".to_string(),
            tenant_id: tenant,
            team_id: None,
            bundle_id: bundle,
            bundle_class: BundleClass::Service,
            hook_name: "handle_hook".to_string(),
            required_scope: "assistant:read".to_string(),
            caller_scopes: vec!["assistant:read".to_string()],
            traceparent: TraceParent::generate(),
            payload: serde_json::json!({}),
        };
        let mut client = UnixStream::connect(&uds_c).await.unwrap();
        write_frame(&mut client, &req_denied).await.unwrap();
        let resp: BrokerInvokeResponse = read_frame(&mut client).await.unwrap();
        assert!(!resp.ok);
        assert_eq!(resp.status_code, 7);

        // Case B: Enable PostHog flag, authorized grant succeeds end-to-end across UDS-C -> broker -> UDS-A -> wasm-host!
        flags.set_for_tenant(tenant, FLAG_SERVICE_AA, true);
        let mut client2 = UnixStream::connect(&uds_c).await.unwrap();
        write_frame(&mut client2, &req_denied).await.unwrap();
        let resp2: BrokerInvokeResponse = read_frame(&mut client2).await.unwrap();
        assert!(resp2.ok, "expected ok, got {:?}", resp2.error_message);
        assert_eq!(resp2.status_code, 0);
        assert_eq!(resp2.payload["host_calls_completed"], 1);

        // Case C: Missing scope fails closed (status_code 7).
        let mut req_bad_scope = req_denied.clone();
        req_bad_scope.required_scope = "assistant:write".to_string();
        let mut client3 = UnixStream::connect(&uds_c).await.unwrap();
        write_frame(&mut client3, &req_bad_scope).await.unwrap();
        let resp3: BrokerInvokeResponse = read_frame(&mut client3).await.unwrap();
        assert!(!resp3.ok);
        assert_eq!(resp3.status_code, 7);

        broker_task.abort();
        wasm_task.abort();
    }
}
