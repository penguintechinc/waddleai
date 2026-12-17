//! Tonic gRPC implementation of `waddleai.assistant.v1.AssistantService`.
//!
//! Enforces:
//! - Two-layer `api_version == "v1"` check on every RPC.
//! - Tenant match check between JWT `AuthContext` and payload `RequestContext` (403 on mismatch).
//! - OIDC scope check (`assistant:read` / `assistant:write`).
//! - UDS-C invocation to `broker` with configurable `on_extension_failure: Closed | Open` (Foundation P9).

use std::path::PathBuf;
use std::pin::Pin;
use std::sync::Arc;
use std::time::Instant;

use aa_protocol::pb::waddleai::assistant::v1::assistant_service_server::AssistantService;
use aa_protocol::pb::waddleai::assistant::v1::{
    AssistantEvent, CreateHandoffRequest, CreateHandoffResponse, EvaluateDocumentRequest,
    EvaluateDocumentResponse, GetEdgeSnapshotRequest, GetEdgeSnapshotResponse, HandleHookRequest,
    HandleHookResponse, HandoffRecord, ImportMemoriesRequest, ImportMemoriesResponse,
    Mem0CompatRequest, Mem0CompatResponse, MemoryRecord, RequestContext, RunDistillationRequest,
    RunDistillationResponse, SubscribeEventsRequest, UniversalActionRequest,
    UniversalActionResponse,
};
use aa_protocol::uds::{read_frame, verify_peer_uid, write_frame};
use aa_protocol::{
    validate_api_version, BrokerInvokeRequest, BrokerInvokeResponse, BundleClass, BundleId,
    OnExtensionFailure, PiiSanitizer, TraceParent, API_VERSION_V1,
};
use tokio::net::UnixStream;
use tokio_stream::Stream;
use tonic::{Request, Response, Status};
use uuid::Uuid;

use crate::auth::{AuthContext, SCOPE_ASSISTANT_READ, SCOPE_ASSISTANT_WRITE};
use crate::telemetry::NativeMetrics;

/// Configuration for [`AssistantGrpcService`].
#[derive(Debug, Clone)]
pub struct NativeServiceConfig {
    /// UDS-C socket path where `broker` listens.
    pub broker_uds_c_socket: PathBuf,
    /// Allowed peer UIDs for `broker` on UDS-C.
    pub allowed_broker_uids: Vec<u32>,
    /// Default AA Class S service bundle UUID invoked for hooks.
    pub service_bundle_id: BundleId,
    /// Failure policy when `broker` or `wasm-host` is unavailable (Foundation P9).
    pub on_extension_failure: OnExtensionFailure,
}

/// Tonic gRPC service implementing `waddleai.assistant.v1.AssistantService`.
pub struct AssistantGrpcService {
    config: NativeServiceConfig,
    metrics: Arc<NativeMetrics>,
    sanitizer: PiiSanitizer,
}

impl AssistantGrpcService {
    /// Creates a new [`AssistantGrpcService`].
    pub fn new(config: NativeServiceConfig, metrics: Arc<NativeMetrics>) -> Self {
        Self {
            config,
            metrics,
            sanitizer: PiiSanitizer::new(),
        }
    }

    fn extract_auth<T>(
        &self,
        req: &Request<T>,
        api_version: &str,
        ctx: Option<&RequestContext>,
        required_scope: &str,
    ) -> Result<AuthContext, Status> {
        validate_api_version(api_version).map_err(Status::invalid_argument)?;

        let auth = req
            .extensions()
            .get::<AuthContext>()
            .cloned()
            .ok_or_else(|| Status::unauthenticated("missing authenticated context"))?;

        // Tenant boundary checked first before scope check (security.md).
        if let Some(rc) = ctx {
            auth.verify_payload_tenant(&rc.tenant_id)?;
        }

        auth.require_scope(required_scope)?;
        Ok(auth)
    }

    async fn invoke_broker(
        &self,
        auth: &AuthContext,
        hook_name: &str,
        required_scope: &str,
        payload: serde_json::Value,
    ) -> Result<BrokerInvokeResponse, Status> {
        let started = Instant::now();
        let req = BrokerInvokeRequest {
            request_id: Uuid::new_v4(),
            api_version: API_VERSION_V1.to_string(),
            tenant_id: auth.tenant_id,
            team_id: None,
            bundle_id: self.config.service_bundle_id,
            bundle_class: BundleClass::Service,
            hook_name: hook_name.to_string(),
            required_scope: required_scope.to_string(),
            caller_scopes: auth.scopes.iter().cloned().collect(),
            traceparent: TraceParent::generate(),
            payload,
        };

        let mut stream = match UnixStream::connect(&self.config.broker_uds_c_socket).await {
            Ok(s) => s,
            Err(err) => {
                self.metrics
                    .broker_invoke_duration_seconds
                    .with_label_values(&[hook_name, "unavailable"])
                    .observe(started.elapsed().as_secs_f64());
                return Err(Status::unavailable(format!(
                    "broker UDS-C unavailable: {err}"
                )));
            }
        };

        if let Err(err) = verify_peer_uid(&stream, &self.config.allowed_broker_uids) {
            self.metrics
                .broker_invoke_duration_seconds
                .with_label_values(&[hook_name, "peer_denied"])
                .observe(started.elapsed().as_secs_f64());
            return Err(Status::permission_denied(format!(
                "broker UDS-C peer check failed: {err}"
            )));
        }

        write_frame(&mut stream, &req)
            .await
            .map_err(|e| Status::unavailable(format!("broker write error: {e}")))?;

        let resp: BrokerInvokeResponse = read_frame(&mut stream)
            .await
            .map_err(|e| Status::unavailable(format!("broker read error: {e}")))?;

        let outcome = if resp.ok { "ok" } else { "error" };
        self.metrics
            .broker_invoke_duration_seconds
            .with_label_values(&[hook_name, outcome])
            .observe(started.elapsed().as_secs_f64());

        if resp.ok {
            Ok(resp)
        } else {
            let msg = resp
                .error_message
                .unwrap_or_else(|| "broker rejected invocation".to_string());
            match resp.status_code {
                3 => Err(Status::invalid_argument(msg)),
                7 => Err(Status::permission_denied(msg)),
                14 => Err(Status::unavailable(msg)),
                _ => Err(Status::internal(msg)),
            }
        }
    }

    fn record_rpc(&self, method: &str, started: Instant, status_label: &str) {
        self.metrics
            .rpc_requests_total
            .with_label_values(&[method, status_label])
            .inc();
        self.metrics
            .rpc_duration_seconds
            .with_label_values(&[method])
            .observe(started.elapsed().as_secs_f64());
    }
}

#[tonic::async_trait]
impl AssistantService for AssistantGrpcService {
    type SubscribeEventsStream =
        Pin<Box<dyn Stream<Item = Result<AssistantEvent, Status>> + Send + 'static>>;

    async fn handle_hook(
        &self,
        request: Request<HandleHookRequest>,
    ) -> Result<Response<HandleHookResponse>, Status> {
        let started = Instant::now();
        let inner = request.get_ref();
        let auth = match self.extract_auth(
            &request,
            &inner.api_version,
            inner.context.as_ref(),
            SCOPE_ASSISTANT_READ,
        ) {
            Ok(a) => a,
            Err(status) => {
                self.record_rpc("HandleHook", started, "denied");
                return Err(status);
            }
        };

        let payload = serde_json::json!({
            "hook_event": inner.hook_event,
            "tool_name": inner.tool_name,
            "active_file_path": inner.active_file_path,
        });

        match self
            .invoke_broker(&auth, "handle_hook", SCOPE_ASSISTANT_READ, payload)
            .await
        {
            Ok(resp) => {
                self.record_rpc("HandleHook", started, "ok");
                Ok(Response::new(HandleHookResponse {
                    allow: true,
                    block_reason: String::new(),
                    injected_context: resp.payload.to_string(),
                    estimated_tokens: 0,
                    warnings: vec![],
                    recalled_memories: vec![],
                    diagnostics: vec![],
                    doc_watch_hits: vec![],
                    active_handoffs: vec![],
                    suggested_tasks: vec![],
                    peer_activities: vec![],
                }))
            }
            Err(err)
                if err.code() == tonic::Code::Unavailable
                    && self.config.on_extension_failure == OnExtensionFailure::Open =>
            {
                // Foundation P9: fail-open hook continues when extension/broker is unavailable.
                self.record_rpc("HandleHook", started, "degraded_open");
                Ok(Response::new(HandleHookResponse {
                    allow: true,
                    block_reason: String::new(),
                    injected_context: String::new(),
                    estimated_tokens: 0,
                    warnings: vec![format!("extension degraded (fail-open): {}", err.message())],
                    recalled_memories: vec![],
                    diagnostics: vec![],
                    doc_watch_hits: vec![],
                    active_handoffs: vec![],
                    suggested_tasks: vec![],
                    peer_activities: vec![],
                }))
            }
            Err(err) => {
                self.record_rpc("HandleHook", started, "error");
                Err(err)
            }
        }
    }

    async fn universal_action(
        &self,
        request: Request<UniversalActionRequest>,
    ) -> Result<Response<UniversalActionResponse>, Status> {
        let started = Instant::now();
        let inner = request.get_ref();
        let required_scope = match inner.verb.as_str() {
            "get" | "list" | "search" => SCOPE_ASSISTANT_READ,
            _ => SCOPE_ASSISTANT_WRITE,
        };
        let auth = self.extract_auth(
            &request,
            &inner.api_version,
            inner.context.as_ref(),
            required_scope,
        )?;

        let hook_name = match (inner.resource.as_str(), inner.verb.as_str()) {
            ("memory", "create") | ("memory", "put") => "store:put_memory",
            ("memory", "search") | ("memory", "list") => "store:search_memories",
            ("task", "create") => "store:create_task",
            ("task", "list") => "store:list_tasks",
            _ => "universal_action",
        };

        let payload = serde_json::json!({
            "resource": inner.resource,
            "verb": inner.verb,
            "title": inner.title,
            "content": inner.body,
            "description": inner.body,
            "query": inner.query,
            "limit": inner.limit,
        });

        let resp = self
            .invoke_broker(&auth, hook_name, required_scope, payload)
            .await?;

        self.record_rpc("UniversalAction", started, "ok");
        Ok(Response::new(UniversalActionResponse {
            ok: resp.ok,
            summary: resp.payload.to_string(),
            total_count: 1,
            memories: vec![],
            tasks: vec![],
            notes: vec![],
            rules: vec![],
            proposals: vec![],
            packages: vec![],
            doc_watches: vec![],
            handoffs: vec![],
            activities: vec![],
        }))
    }

    async fn mem0_compat(
        &self,
        request: Request<Mem0CompatRequest>,
    ) -> Result<Response<Mem0CompatResponse>, Status> {
        let started = Instant::now();
        let inner = request.get_ref();
        let required_scope = if inner.operation == "search" {
            SCOPE_ASSISTANT_READ
        } else {
            SCOPE_ASSISTANT_WRITE
        };
        let auth = self.extract_auth(
            &request,
            &inner.api_version,
            inner.context.as_ref(),
            required_scope,
        )?;

        let hook = if inner.operation == "search" {
            "store:search_memories"
        } else {
            "store:put_memory"
        };
        let resp = self
            .invoke_broker(
                &auth,
                hook,
                required_scope,
                serde_json::json!({
                    "title": inner.operation,
                    "content": inner.content,
                    "query": inner.query,
                    "limit": inner.limit,
                }),
            )
            .await?;

        self.record_rpc("Mem0Compat", started, "ok");
        Ok(Response::new(Mem0CompatResponse {
            ok: resp.ok,
            message: resp.payload.to_string(),
            memory: None,
            memories: vec![],
        }))
    }

    async fn evaluate_document(
        &self,
        request: Request<EvaluateDocumentRequest>,
    ) -> Result<Response<EvaluateDocumentResponse>, Status> {
        let started = Instant::now();
        let inner = request.get_ref();
        let _auth = self.extract_auth(
            &request,
            &inner.api_version,
            inner.context.as_ref(),
            SCOPE_ASSISTANT_READ,
        )?;

        self.record_rpc("EvaluateDocument", started, "ok");
        Ok(Response::new(EvaluateDocumentResponse {
            file_path: inner.file_path.clone(),
            diagnostics: vec![],
            hover: None,
            code_actions: vec![],
            matched_rules: vec![],
            doc_watch_hits: vec![],
            has_blocking_diagnostics: false,
            evaluation_ms: started.elapsed().as_millis() as u64,
        }))
    }

    async fn get_edge_snapshot(
        &self,
        request: Request<GetEdgeSnapshotRequest>,
    ) -> Result<Response<GetEdgeSnapshotResponse>, Status> {
        let started = Instant::now();
        let inner = request.get_ref();
        let _auth = self.extract_auth(
            &request,
            &inner.api_version,
            inner.context.as_ref(),
            SCOPE_ASSISTANT_READ,
        )?;

        self.record_rpc("GetEdgeSnapshot", started, "ok");
        Ok(Response::new(GetEdgeSnapshotResponse {
            snapshot_unix_ms: chrono::Utc::now().timestamp_millis(),
            generation: 1,
            rules: vec![],
            doc_watches: vec![],
            recent_activities: vec![],
            pinned_memories: vec![],
            active_packages: vec![],
            active_handoffs: vec![],
            open_tasks: vec![],
            active_diagnostics: vec![],
        }))
    }

    async fn create_handoff(
        &self,
        request: Request<CreateHandoffRequest>,
    ) -> Result<Response<CreateHandoffResponse>, Status> {
        let started = Instant::now();
        let inner = request.get_ref();
        let auth = self.extract_auth(
            &request,
            &inner.api_version,
            inner.context.as_ref(),
            SCOPE_ASSISTANT_WRITE,
        )?;

        let (clean_summary, _) = self.sanitizer.sanitize_text(&inner.summary);
        let now = chrono::Utc::now().timestamp_millis();
        let ttl_ms = inner.ttl_seconds.max(60) * 1000;

        self.record_rpc("CreateHandoff", started, "ok");
        Ok(Response::new(CreateHandoffResponse {
            handoff: Some(HandoffRecord {
                id: Uuid::new_v4().to_string(),
                tenant_id: auth.tenant_id.to_string(),
                team_id: inner
                    .context
                    .as_ref()
                    .map(|c| c.team_id.clone())
                    .unwrap_or_default(),
                workspace_id: inner
                    .context
                    .as_ref()
                    .map(|c| c.workspace_id.clone())
                    .unwrap_or_default(),
                from_session_id: inner
                    .context
                    .as_ref()
                    .map(|c| c.session_id.clone())
                    .unwrap_or_default(),
                to_session_id: inner.to_session_id.clone(),
                from_pane_id: inner
                    .context
                    .as_ref()
                    .map(|c| c.pane_id.clone())
                    .unwrap_or_default(),
                to_pane_id: inner.to_pane_id.clone(),
                from_harness: inner
                    .context
                    .as_ref()
                    .map(|c| c.harness_kind)
                    .unwrap_or_default(),
                to_harness: inner.to_harness,
                status_code: aa_protocol::HandoffStatus::Open.as_i32(),
                title: inner.title.clone(),
                summary: clean_summary,
                open_files: inner.open_files.clone(),
                next_steps: inner.next_steps.clone(),
                blocker_notes: inner.blocker_notes.clone(),
                task_ids: inner.task_ids.clone(),
                memory_ids: inner.memory_ids.clone(),
                created_at_unix_ms: now,
                expires_at_unix_ms: now + ttl_ms,
            }),
        }))
    }

    async fn run_distillation(
        &self,
        request: Request<RunDistillationRequest>,
    ) -> Result<Response<RunDistillationResponse>, Status> {
        let started = Instant::now();
        let inner = request.get_ref();
        let _auth = self.extract_auth(
            &request,
            &inner.api_version,
            inner.context.as_ref(),
            SCOPE_ASSISTANT_WRITE,
        )?;

        self.record_rpc("RunDistillation", started, "ok");
        Ok(Response::new(RunDistillationResponse {
            run_id: Uuid::new_v4().to_string(),
            examined_events: 0,
            distilled_memories: vec![],
            candidate_packages: vec![],
            rule_proposals: vec![],
            completed_at_unix_ms: chrono::Utc::now().timestamp_millis(),
        }))
    }

    async fn import_memories(
        &self,
        request: Request<ImportMemoriesRequest>,
    ) -> Result<Response<ImportMemoriesResponse>, Status> {
        let started = Instant::now();
        let inner = request.get_ref();
        let auth = self.extract_auth(
            &request,
            &inner.api_version,
            inner.context.as_ref(),
            SCOPE_ASSISTANT_WRITE,
        )?;

        let mut imported = Vec::new();
        for item in &inner.items {
            let (clean_content, sanitized) = self.sanitizer.sanitize_text(&item.content);
            let now = chrono::Utc::now().timestamp_millis();
            imported.push(MemoryRecord {
                id: Uuid::new_v4().to_string(),
                tenant_id: auth.tenant_id.to_string(),
                team_id: String::new(),
                workspace_id: inner
                    .context
                    .as_ref()
                    .map(|c| c.workspace_id.clone())
                    .unwrap_or_default(),
                user_id: String::new(),
                scope_code: item.scope_code,
                domain_code: item.domain_code,
                status_code: 1,
                lesson_kind: item.lesson_kind,
                title: item.title.clone(),
                content: clean_content,
                tags: item.tags.clone(),
                file_refs: item.file_refs.clone(),
                relevance_score: 1.0,
                recall_count: 0,
                created_at_unix_ms: now,
                updated_at_unix_ms: now,
                sanitized,
            });
        }

        let examined = inner.items.len() as u32;
        let imported_count = if inner.dry_run {
            0
        } else {
            imported.len() as u32
        };
        self.record_rpc("ImportMemories", started, "ok");
        Ok(Response::new(ImportMemoriesResponse {
            examined_count: examined,
            imported_count,
            skipped_duplicate_count: 0,
            rejected_count: 0,
            errors: vec![],
            imported_memories: if inner.dry_run { vec![] } else { imported },
        }))
    }

    async fn subscribe_events(
        &self,
        request: Request<SubscribeEventsRequest>,
    ) -> Result<Response<Self::SubscribeEventsStream>, Status> {
        let started = Instant::now();
        let inner = request.get_ref();
        let _auth = self.extract_auth(
            &request,
            &inner.api_version,
            inner.context.as_ref(),
            SCOPE_ASSISTANT_READ,
        )?;

        let (_tx, rx) = tokio::sync::mpsc::channel::<Result<AssistantEvent, Status>>(8);
        self.record_rpc("SubscribeEvents", started, "ok");
        Ok(Response::new(Box::pin(
            tokio_stream::wrappers::ReceiverStream::new(rx),
        )))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;
    use std::time::Duration;

    use aa_protocol::pb::waddleai::assistant::v1::MemoryImportItem;
    use aa_protocol::uds::current_effective_uid;
    use aa_protocol::TenantId;
    use tokio::net::UnixListener;
    use tonic::Code;

    fn authed_request<T>(payload: T, tenant_id: TenantId, scopes: &[&str]) -> Request<T> {
        let mut req = Request::new(payload);
        req.extensions_mut().insert(AuthContext {
            tenant_id,
            subject: "test-subject".to_string(),
            scopes: scopes.iter().map(|s| (*s).to_string()).collect(),
            spiffe_id: Some("spiffe://penguintech.io/alpha/test".to_string()),
        });
        req
    }

    fn make_service(
        broker_socket: PathBuf,
        allowed_uids: Vec<u32>,
        on_failure: OnExtensionFailure,
    ) -> AssistantGrpcService {
        AssistantGrpcService::new(
            NativeServiceConfig {
                broker_uds_c_socket: broker_socket,
                allowed_broker_uids: allowed_uids,
                service_bundle_id: BundleId::new_v4(),
                on_extension_failure: on_failure,
            },
            Arc::new(NativeMetrics::new().unwrap()),
        )
    }

    async fn spawn_mock_broker<F>(sock: PathBuf, handler: F) -> tokio::task::JoinHandle<()>
    where
        F: Fn(BrokerInvokeRequest) -> Option<BrokerInvokeResponse> + Send + Sync + 'static,
    {
        let handler = Arc::new(handler);
        let listener = UnixListener::bind(&sock).unwrap();
        tokio::spawn(async move {
            loop {
                let Ok((mut stream, _)) = listener.accept().await else {
                    break;
                };
                let h = Arc::clone(&handler);
                tokio::spawn(async move {
                    if let Ok(req) = read_frame::<_, BrokerInvokeRequest>(&mut stream).await {
                        if let Some(resp) = h(req) {
                            let _ = write_frame(&mut stream, &resp).await;
                        }
                    }
                });
            }
        })
    }

    #[tokio::test]
    async fn extract_auth_checks_version_context_tenant_and_scope() {
        let dir = tempfile::tempdir().unwrap();
        let svc = make_service(
            dir.path().join("missing.sock"),
            vec![current_effective_uid()],
            OnExtensionFailure::Closed,
        );
        let tenant = TenantId::new_v4();

        // Unauthenticated (missing AuthContext extension).
        let req_no_auth = Request::new(EvaluateDocumentRequest {
            api_version: "v1".to_string(),
            ..Default::default()
        });
        assert_eq!(
            svc.evaluate_document(req_no_auth).await.unwrap_err().code(),
            Code::Unauthenticated
        );

        // Invalid api_version.
        let req_bad_ver = authed_request(
            EvaluateDocumentRequest {
                api_version: "v2".to_string(),
                ..Default::default()
            },
            tenant,
            &[SCOPE_ASSISTANT_READ],
        );
        assert_eq!(
            svc.evaluate_document(req_bad_ver).await.unwrap_err().code(),
            Code::InvalidArgument
        );

        // Tenant mismatch.
        let req_bad_tenant = authed_request(
            EvaluateDocumentRequest {
                api_version: "v1".to_string(),
                context: Some(RequestContext {
                    tenant_id: TenantId::new_v4().to_string(),
                    ..Default::default()
                }),
                ..Default::default()
            },
            tenant,
            &[SCOPE_ASSISTANT_READ],
        );
        assert_eq!(
            svc.evaluate_document(req_bad_tenant)
                .await
                .unwrap_err()
                .code(),
            Code::PermissionDenied
        );

        // Missing scope.
        let req_no_scope = authed_request(
            EvaluateDocumentRequest {
                api_version: "v1".to_string(),
                ..Default::default()
            },
            tenant,
            &["other:read"],
        );
        assert_eq!(
            svc.evaluate_document(req_no_scope)
                .await
                .unwrap_err()
                .code(),
            Code::PermissionDenied
        );
    }

    #[tokio::test]
    async fn invoke_broker_error_status_codes_peer_uid_and_read_error() {
        let dir = tempfile::tempdir().unwrap();
        let sock = dir.path().join("mock-broker.sock");
        let tenant = TenantId::new_v4();

        let broker_task = spawn_mock_broker(sock.clone(), |req| match req.hook_name.as_str() {
            "err_3" => Some(BrokerInvokeResponse {
                request_id: req.request_id,
                ok: false,
                status_code: 3,
                payload: serde_json::Value::Null,
                error_message: Some("bad arg".to_string()),
            }),
            "err_7" => Some(BrokerInvokeResponse {
                request_id: req.request_id,
                ok: false,
                status_code: 7,
                payload: serde_json::Value::Null,
                error_message: Some("denied".to_string()),
            }),
            "err_14" => Some(BrokerInvokeResponse {
                request_id: req.request_id,
                ok: false,
                status_code: 14,
                payload: serde_json::Value::Null,
                error_message: Some("unavailable".to_string()),
            }),
            "err_other" => Some(BrokerInvokeResponse {
                request_id: req.request_id,
                ok: false,
                status_code: 13,
                payload: serde_json::Value::Null,
                error_message: None,
            }),
            "drop_conn" => None,
            _ => Some(BrokerInvokeResponse {
                request_id: req.request_id,
                ok: true,
                status_code: 0,
                payload: serde_json::json!({"hook": req.hook_name}),
                error_message: None,
            }),
        })
        .await;
        tokio::time::sleep(Duration::from_millis(15)).await;

        let svc = make_service(
            sock.clone(),
            vec![current_effective_uid()],
            OnExtensionFailure::Closed,
        );
        let auth = AuthContext {
            tenant_id: tenant,
            subject: "sub".to_string(),
            scopes: HashSet::from([
                SCOPE_ASSISTANT_READ.to_string(),
                SCOPE_ASSISTANT_WRITE.to_string(),
            ]),
            spiffe_id: None,
        };

        assert_eq!(
            svc.invoke_broker(&auth, "err_3", SCOPE_ASSISTANT_READ, serde_json::json!({}))
                .await
                .unwrap_err()
                .code(),
            Code::InvalidArgument
        );
        assert_eq!(
            svc.invoke_broker(&auth, "err_7", SCOPE_ASSISTANT_READ, serde_json::json!({}))
                .await
                .unwrap_err()
                .code(),
            Code::PermissionDenied
        );
        assert_eq!(
            svc.invoke_broker(&auth, "err_14", SCOPE_ASSISTANT_READ, serde_json::json!({}))
                .await
                .unwrap_err()
                .code(),
            Code::Unavailable
        );
        assert_eq!(
            svc.invoke_broker(
                &auth,
                "err_other",
                SCOPE_ASSISTANT_READ,
                serde_json::json!({})
            )
            .await
            .unwrap_err()
            .code(),
            Code::Internal
        );
        assert_eq!(
            svc.invoke_broker(
                &auth,
                "drop_conn",
                SCOPE_ASSISTANT_READ,
                serde_json::json!({})
            )
            .await
            .unwrap_err()
            .code(),
            Code::Unavailable
        );

        // Peer UID mismatch -> PermissionDenied.
        let svc_bad_uid = make_service(sock, vec![u32::MAX], OnExtensionFailure::Closed);
        assert_eq!(
            svc_bad_uid
                .invoke_broker(&auth, "ok", SCOPE_ASSISTANT_READ, serde_json::json!({}))
                .await
                .unwrap_err()
                .code(),
            Code::PermissionDenied
        );

        // HandleHook closed failure when broker socket does not exist -> Unavailable.
        let svc_closed = make_service(
            dir.path().join("no-broker.sock"),
            vec![current_effective_uid()],
            OnExtensionFailure::Closed,
        );
        let req = authed_request(
            HandleHookRequest {
                api_version: "v1".to_string(),
                hook_event: "pre_tool_use".to_string(),
                ..Default::default()
            },
            tenant,
            &[SCOPE_ASSISTANT_READ],
        );
        assert_eq!(
            svc_closed.handle_hook(req).await.unwrap_err().code(),
            Code::Unavailable
        );

        broker_task.abort();
    }

    #[tokio::test]
    async fn universal_action_and_mem0_compat_route_all_hooks() {
        let dir = tempfile::tempdir().unwrap();
        let sock = dir.path().join("broker-routes.sock");
        let tenant = TenantId::new_v4();

        let broker_task = spawn_mock_broker(sock.clone(), |req| {
            Some(BrokerInvokeResponse {
                request_id: req.request_id,
                ok: true,
                status_code: 0,
                payload: serde_json::json!({"hook": req.hook_name}),
                error_message: None,
            })
        })
        .await;
        tokio::time::sleep(Duration::from_millis(15)).await;

        let svc = make_service(
            sock,
            vec![current_effective_uid()],
            OnExtensionFailure::Closed,
        );

        let cases = [
            ("memory", "create", "store:put_memory"),
            ("memory", "put", "store:put_memory"),
            ("memory", "search", "store:search_memories"),
            ("memory", "list", "store:search_memories"),
            ("task", "create", "store:create_task"),
            ("task", "list", "store:list_tasks"),
            ("note", "get", "universal_action"),
            ("note", "delete", "universal_action"),
        ];
        for (resource, verb, expected_hook) in cases {
            let req = authed_request(
                UniversalActionRequest {
                    api_version: "v1".to_string(),
                    resource: resource.to_string(),
                    verb: verb.to_string(),
                    ..Default::default()
                },
                tenant,
                &[SCOPE_ASSISTANT_READ, SCOPE_ASSISTANT_WRITE],
            );
            let resp = svc.universal_action(req).await.unwrap().into_inner();
            assert!(resp.ok);
            assert!(
                resp.summary.contains(expected_hook),
                "expected {expected_hook} in {}",
                resp.summary
            );
        }

        // mem0_compat: search (read) and add (write).
        for (op, expected_hook) in [
            ("search", "store:search_memories"),
            ("add", "store:put_memory"),
        ] {
            let req = authed_request(
                Mem0CompatRequest {
                    api_version: "v1".to_string(),
                    operation: op.to_string(),
                    content: "hello".to_string(),
                    query: "hello".to_string(),
                    limit: 5,
                    ..Default::default()
                },
                tenant,
                &[SCOPE_ASSISTANT_READ, SCOPE_ASSISTANT_WRITE],
            );
            let resp = svc.mem0_compat(req).await.unwrap().into_inner();
            assert!(resp.ok);
            assert!(resp.message.contains(expected_hook));
        }

        broker_task.abort();
    }

    #[tokio::test]
    async fn local_rpcs_evaluate_snapshot_handoff_distillation_import_and_subscribe() {
        let dir = tempfile::tempdir().unwrap();
        let svc = make_service(
            dir.path().join("unused.sock"),
            vec![current_effective_uid()],
            OnExtensionFailure::Closed,
        );
        let tenant = TenantId::new_v4();

        // 1. EvaluateDocument
        let eval = svc
            .evaluate_document(authed_request(
                EvaluateDocumentRequest {
                    api_version: "v1".to_string(),
                    file_path: "src/main.rs".to_string(),
                    ..Default::default()
                },
                tenant,
                &[SCOPE_ASSISTANT_READ],
            ))
            .await
            .unwrap()
            .into_inner();
        assert_eq!(eval.file_path, "src/main.rs");
        assert!(!eval.has_blocking_diagnostics);

        // 2. GetEdgeSnapshot
        let snap = svc
            .get_edge_snapshot(authed_request(
                GetEdgeSnapshotRequest {
                    api_version: "v1".to_string(),
                    ..Default::default()
                },
                tenant,
                &[SCOPE_ASSISTANT_READ],
            ))
            .await
            .unwrap()
            .into_inner();
        assert_eq!(snap.generation, 1);

        // 3. CreateHandoff (with context + PII summary + clamped TTL)
        let handoff = svc
            .create_handoff(authed_request(
                CreateHandoffRequest {
                    api_version: "v1".to_string(),
                    context: Some(RequestContext {
                        tenant_id: tenant.to_string(),
                        team_id: "team-1".to_string(),
                        workspace_id: "ws-1".to_string(),
                        session_id: "sess-1".to_string(),
                        pane_id: "pane-1".to_string(),
                        harness_kind: 1,
                        ..Default::default()
                    }),
                    title: "Handoff".to_string(),
                    summary: "Contact alice@example.com for details".to_string(),
                    ttl_seconds: 10,
                    ..Default::default()
                },
                tenant,
                &[SCOPE_ASSISTANT_WRITE],
            ))
            .await
            .unwrap()
            .into_inner()
            .handoff
            .unwrap();
        assert_eq!(handoff.tenant_id, tenant.to_string());
        assert_eq!(handoff.team_id, "team-1");
        assert!(!handoff.summary.contains("alice@example.com"));
        assert_eq!(
            handoff.expires_at_unix_ms - handoff.created_at_unix_ms,
            60_000
        );

        // 4. RunDistillation
        let dist = svc
            .run_distillation(authed_request(
                RunDistillationRequest {
                    api_version: "v1".to_string(),
                    ..Default::default()
                },
                tenant,
                &[SCOPE_ASSISTANT_WRITE],
            ))
            .await
            .unwrap()
            .into_inner();
        assert!(!dist.run_id.is_empty());

        // 5. ImportMemories (real import and dry_run)
        let item = MemoryImportItem {
            title: "Rule".to_string(),
            content: "Email bob@example.com".to_string(),
            scope_code: 1,
            domain_code: 1,
            lesson_kind: 1,
            tags: vec!["ops".to_string()],
            file_refs: vec!["README.md".to_string()],
            ..Default::default()
        };
        let imp = svc
            .import_memories(authed_request(
                ImportMemoriesRequest {
                    api_version: "v1".to_string(),
                    context: Some(RequestContext {
                        tenant_id: tenant.to_string(),
                        workspace_id: "ws-1".to_string(),
                        ..Default::default()
                    }),
                    dry_run: false,
                    items: vec![item.clone()],
                    ..Default::default()
                },
                tenant,
                &[SCOPE_ASSISTANT_WRITE],
            ))
            .await
            .unwrap()
            .into_inner();
        assert_eq!(imp.examined_count, 1);
        assert_eq!(imp.imported_count, 1);
        assert_eq!(imp.imported_memories.len(), 1);
        assert!(imp.imported_memories[0].sanitized);

        let imp_dry = svc
            .import_memories(authed_request(
                ImportMemoriesRequest {
                    api_version: "v1".to_string(),
                    dry_run: true,
                    items: vec![item],
                    ..Default::default()
                },
                tenant,
                &[SCOPE_ASSISTANT_WRITE],
            ))
            .await
            .unwrap()
            .into_inner();
        assert_eq!(imp_dry.examined_count, 1);
        assert_eq!(imp_dry.imported_count, 0);
        assert!(imp_dry.imported_memories.is_empty());

        // 6. SubscribeEvents
        let sub = svc
            .subscribe_events(authed_request(
                SubscribeEventsRequest {
                    api_version: "v1".to_string(),
                    ..Default::default()
                },
                tenant,
                &[SCOPE_ASSISTANT_READ],
            ))
            .await;
        assert!(sub.is_ok());
    }
}
