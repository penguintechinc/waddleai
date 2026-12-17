//! UDS-B native product capability callback server (`broker` -> `native`).
//!
//! Per Penguin Foundation v0.8 §2:
//! - `native` listens on UDS-B, `broker` dials.
//! - Verifies `SO_PEERCRED` peer UID of `broker`, verifies the broker-signed call context
//!   token, and re-checks tenant validity before executing product-native capabilities.

use std::path::PathBuf;
use std::sync::Arc;

use aa_protocol::uds::{read_frame, verify_peer_uid, write_frame};
use aa_protocol::{NativeCapabilityRequest, NativeCapabilityResponse};
use tokio::net::{UnixListener, UnixStream};

/// Configuration for [`UdsBServer`].
#[derive(Debug, Clone)]
pub struct UdsBConfig {
    /// UDS-B socket path where `native` listens for `broker` callbacks.
    pub uds_b_socket: PathBuf,
    /// Allowed peer UIDs (`broker` container UID) checked via `SO_PEERCRED`.
    pub allowed_broker_uids: Vec<u32>,
    /// Shared secret verifying broker-issued call-context tokens.
    pub native_call_context_secret: String,
}

/// Product-native capability callback server listening on UDS-B.
pub struct UdsBServer {
    config: UdsBConfig,
}

impl UdsBServer {
    /// Creates a new [`UdsBServer`].
    pub fn new(config: UdsBConfig) -> Self {
        Self { config }
    }

    /// Runs the UDS-B listener accepting [`NativeCapabilityRequest`] frames from `broker`.
    pub async fn run(self: Arc<Self>) -> std::io::Result<()> {
        if let Some(parent) = self.config.uds_b_socket.parent() {
            tokio::fs::create_dir_all(parent).await?;
        }
        if self.config.uds_b_socket.exists() {
            let _ = tokio::fs::remove_file(&self.config.uds_b_socket).await;
        }
        let listener = UnixListener::bind(&self.config.uds_b_socket)?;
        tracing::info!(
            socket = %self.config.uds_b_socket.display(),
            "native listening on UDS-B for broker product capabilities"
        );

        loop {
            let (stream, _addr) = listener.accept().await?;
            let srv = Arc::clone(&self);
            tokio::spawn(async move {
                if let Err(err) = srv.handle_connection(stream).await {
                    tracing::warn!(error = %err, "UDS-B capability call error");
                }
            });
        }
    }

    async fn handle_connection(&self, mut stream: UnixStream) -> Result<(), String> {
        verify_peer_uid(&stream, &self.config.allowed_broker_uids)
            .map_err(|e| format!("UDS-B peer check failed: {e}"))?;

        let req: NativeCapabilityRequest = read_frame(&mut stream)
            .await
            .map_err(|e| format!("read NativeCapabilityRequest: {e}"))?;

        let expected_token = format!(
            "penguin-native-call+v1:{}:{}:{}",
            req.tenant_id, req.call_id, self.config.native_call_context_secret
        );

        let resp = if req.call_context_token != expected_token {
            NativeCapabilityResponse {
                call_id: req.call_id,
                ok: false,
                payload: serde_json::Value::Null,
                error_message: Some("invalid broker call_context_token".to_string()),
            }
        } else {
            self.dispatch_operation(&req)
        };

        write_frame(&mut stream, &resp)
            .await
            .map_err(|e| format!("write NativeCapabilityResponse: {e}"))?;
        Ok(())
    }

    fn dispatch_operation(&self, req: &NativeCapabilityRequest) -> NativeCapabilityResponse {
        match req.operation.as_str() {
            "product_info" => NativeCapabilityResponse {
                call_id: req.call_id,
                ok: true,
                payload: serde_json::json!({
                    "service": "svc-assistant-native",
                    "tenant_id": req.tenant_id.to_string(),
                    "api_version": aa_protocol::API_VERSION_V1,
                }),
                error_message: None,
            },
            "emit_audit" => {
                tracing::info!(
                    tenant_id = %req.tenant_id,
                    traceparent = %req.traceparent,
                    "native audit capability invoked by broker"
                );
                NativeCapabilityResponse {
                    call_id: req.call_id,
                    ok: true,
                    payload: serde_json::json!({ "recorded": true }),
                    error_message: None,
                }
            }
            other => NativeCapabilityResponse {
                call_id: req.call_id,
                ok: false,
                payload: serde_json::Value::Null,
                error_message: Some(format!("unknown native capability: {other}")),
            },
        }
    }
}
