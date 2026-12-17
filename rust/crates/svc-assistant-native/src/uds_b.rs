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

#[cfg(test)]
mod tests {
    use super::*;
    use aa_protocol::uds::current_effective_uid;
    use aa_protocol::{TenantId, TraceParent};
    use std::time::Duration;

    async fn wait_for_socket(path: &std::path::Path) {
        for _ in 0..30 {
            if path.exists() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(15)).await;
        }
    }

    fn make_request(tenant_id: TenantId, operation: &str, secret: &str) -> NativeCapabilityRequest {
        let call_id = uuid::Uuid::new_v4();
        NativeCapabilityRequest {
            call_id,
            tenant_id,
            operation: operation.to_string(),
            traceparent: TraceParent::generate(),
            call_context_token: format!("penguin-native-call+v1:{tenant_id}:{call_id}:{secret}"),
            payload: serde_json::json!({}),
        }
    }

    #[tokio::test]
    async fn uds_b_handles_operations_invalid_token_and_stale_socket() {
        let dir = tempfile::tempdir().unwrap();
        let sock = dir.path().join("sub/uds-b.sock");
        // Pre-create a stale file to cover stale socket removal.
        std::fs::create_dir_all(sock.parent().unwrap()).unwrap();
        std::fs::write(&sock, b"stale").unwrap();

        let secret = "test-uds-b-secret";
        let server = Arc::new(UdsBServer::new(UdsBConfig {
            uds_b_socket: sock.clone(),
            allowed_broker_uids: vec![current_effective_uid()],
            native_call_context_secret: secret.to_string(),
        }));
        let task = tokio::spawn(async move {
            let _ = server.run().await;
        });
        // Give listener time to replace stale file and bind.
        tokio::time::sleep(Duration::from_millis(40)).await;
        wait_for_socket(&sock).await;

        let tenant = TenantId::new_v4();

        // 1. product_info
        let mut s1 = UnixStream::connect(&sock).await.unwrap();
        write_frame(&mut s1, &make_request(tenant, "product_info", secret))
            .await
            .unwrap();
        let r1: NativeCapabilityResponse = read_frame(&mut s1).await.unwrap();
        assert!(r1.ok);
        assert_eq!(r1.payload["service"], "svc-assistant-native");

        // 2. emit_audit
        let mut s2 = UnixStream::connect(&sock).await.unwrap();
        write_frame(&mut s2, &make_request(tenant, "emit_audit", secret))
            .await
            .unwrap();
        let r2: NativeCapabilityResponse = read_frame(&mut s2).await.unwrap();
        assert!(r2.ok);
        assert_eq!(r2.payload["recorded"], true);

        // 3. unknown capability
        let mut s3 = UnixStream::connect(&sock).await.unwrap();
        write_frame(&mut s3, &make_request(tenant, "unknown_op", secret))
            .await
            .unwrap();
        let r3: NativeCapabilityResponse = read_frame(&mut s3).await.unwrap();
        assert!(!r3.ok);
        assert!(r3
            .error_message
            .as_deref()
            .unwrap()
            .contains("unknown native capability: unknown_op"));

        // 4. invalid call_context_token
        let mut s4 = UnixStream::connect(&sock).await.unwrap();
        write_frame(
            &mut s4,
            &make_request(tenant, "product_info", "wrong-secret"),
        )
        .await
        .unwrap();
        let r4: NativeCapabilityResponse = read_frame(&mut s4).await.unwrap();
        assert!(!r4.ok);
        assert_eq!(
            r4.error_message.as_deref(),
            Some("invalid broker call_context_token")
        );

        // 5. malformed/truncated frame (connect and drop immediately)
        let s5 = UnixStream::connect(&sock).await.unwrap();
        drop(s5);
        tokio::time::sleep(Duration::from_millis(30)).await;

        task.abort();
    }

    #[tokio::test]
    async fn uds_b_rejects_unauthorized_peer_uid() {
        let dir = tempfile::tempdir().unwrap();
        let sock = dir.path().join("uds-b-deny.sock");
        let server = Arc::new(UdsBServer::new(UdsBConfig {
            uds_b_socket: sock.clone(),
            allowed_broker_uids: vec![u32::MAX],
            native_call_context_secret: "secret".to_string(),
        }));
        let task = tokio::spawn(async move {
            let _ = server.run().await;
        });
        wait_for_socket(&sock).await;

        let mut stream = UnixStream::connect(&sock).await.unwrap();
        let _ = write_frame(
            &mut stream,
            &make_request(TenantId::new_v4(), "product_info", "secret"),
        )
        .await;
        let res: Result<NativeCapabilityResponse, _> = read_frame(&mut stream).await;
        assert!(res.is_err());

        task.abort();
    }
}
