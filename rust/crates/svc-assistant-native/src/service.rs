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
