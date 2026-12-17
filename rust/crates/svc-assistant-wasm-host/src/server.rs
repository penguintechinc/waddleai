//! UDS-A listener for `svc-assistant-wasm-host` with separate Class S and Class A
//! socket paths and `SO_PEERCRED` peer UID enforcement.

use std::path::PathBuf;
use std::sync::Arc;

use aa_protocol::uds::{read_frame, verify_peer_uid, write_frame};
use aa_protocol::{BundleClass, InvokeEnd, UdsFrame};
use tokio::net::{UnixListener, UnixStream};
use tokio::sync::mpsc;

use crate::engine::{PendingHostCall, WasmHostEngine};

/// Configuration for the UDS-A listeners inside `svc-assistant-wasm-host`.
#[derive(Debug, Clone)]
pub struct WasmHostConfig {
    /// UDS-A socket path for Class S (service) bundles.
    pub class_s_socket: PathBuf,
    /// UDS-A socket path for Class A (app) bundles.
    pub class_a_socket: PathBuf,
    /// Allowed peer UIDs (the `broker` container's UID) checked via `SO_PEERCRED`.
    pub allowed_broker_uids: Vec<u32>,
}

/// UDS-A server dispatching `InvokeStart` -> WASM execution -> `HostCall` round-trips -> `InvokeEnd`.
pub struct WasmHostServer {
    config: WasmHostConfig,
    engine: Arc<WasmHostEngine>,
}

impl WasmHostServer {
    /// Creates a new [`WasmHostServer`] wrapping a shared [`WasmHostEngine`].
    pub fn new(config: WasmHostConfig, engine: Arc<WasmHostEngine>) -> Self {
        Self { config, engine }
    }

    /// Binds a single class-specific UDS-A listener and serves connections until cancelled.
    pub async fn serve_class_socket(
        socket_path: PathBuf,
        expected_class: BundleClass,
        allowed_broker_uids: Vec<u32>,
        engine: Arc<WasmHostEngine>,
    ) -> std::io::Result<()> {
        if let Some(parent) = socket_path.parent() {
            tokio::fs::create_dir_all(parent).await?;
        }
        if socket_path.exists() {
            let _ = tokio::fs::remove_file(&socket_path).await;
        }
        let listener = UnixListener::bind(&socket_path)?;
        tracing::info!(
            socket = %socket_path.display(),
            bundle_class = %expected_class,
            "wasm-host listening on UDS-A"
        );

        loop {
            let (stream, _addr) = listener.accept().await?;
            let allowed = allowed_broker_uids.clone();
            let eng = Arc::clone(&engine);
            tokio::spawn(async move {
                if let Err(err) =
                    handle_uds_a_connection(stream, expected_class, &allowed, eng).await
                {
                    tracing::warn!(
                        bundle_class = %expected_class,
                        error = %err,
                        "UDS-A invocation stream terminated with error"
                    );
                }
            });
        }
    }

    /// Runs both Class S and Class A UDS-A listeners concurrently.
    pub async fn run(self) -> std::io::Result<()> {
        let s_fut = Self::serve_class_socket(
            self.config.class_s_socket.clone(),
            BundleClass::Service,
            self.config.allowed_broker_uids.clone(),
            Arc::clone(&self.engine),
        );
        let a_fut = Self::serve_class_socket(
            self.config.class_a_socket.clone(),
            BundleClass::App,
            self.config.allowed_broker_uids.clone(),
            Arc::clone(&self.engine),
        );
        tokio::try_join!(s_fut, a_fut)?;
        Ok(())
    }
}

async fn handle_uds_a_connection(
    mut stream: UnixStream,
    expected_class: BundleClass,
    allowed_broker_uids: &[u32],
    engine: Arc<WasmHostEngine>,
) -> Result<(), String> {
    let peer_uid = verify_peer_uid(&stream, allowed_broker_uids)
        .map_err(|err| format!("peer check: {err}"))?;
    tracing::debug!(peer_uid, bundle_class = %expected_class, "accepted UDS-A broker connection");

    let first_frame: UdsFrame = read_frame(&mut stream)
        .await
        .map_err(|err| format!("read InvokeStart: {err}"))?;

    let start = match first_frame {
        UdsFrame::InvokeStart(start) => start,
        other => {
            return Err(format!("expected InvokeStart frame, got {other:?}"));
        }
    };

    if start.bundle_class != expected_class {
        let end = UdsFrame::InvokeEnd(InvokeEnd {
            invocation_id: start.invocation_id,
            ok: false,
            output: serde_json::Value::Null,
            fuel_consumed: 0,
            error_message: Some(format!(
                "class separation violation: socket serves {}, got {}",
                expected_class, start.bundle_class
            )),
        });
        let _ = write_frame(&mut stream, &end).await;
        return Err("bundle class mismatch on UDS-A socket".to_string());
    }

    let (host_call_tx, mut host_call_rx) = mpsc::channel::<PendingHostCall>(16);
    let start_clone = start.clone();
    let exec_handle =
        tokio::task::spawn_blocking(move || engine.execute_sync(&start_clone, host_call_tx));

    // Pump HostCall <-> HostResponse frames over UDS-A while the guest executes.
    while let Some(pending) = host_call_rx.recv().await {
        let call_frame = UdsFrame::HostCall(pending.call);
        write_frame(&mut stream, &call_frame)
            .await
            .map_err(|err| format!("write HostCall: {err}"))?;

        let response_frame: UdsFrame = read_frame(&mut stream)
            .await
            .map_err(|err| format!("read HostResponse: {err}"))?;

        match response_frame {
            UdsFrame::HostResponse(resp) => {
                let _ = pending.reply_tx.send(resp);
            }
            other => {
                return Err(format!("expected HostResponse frame, got {other:?}"));
            }
        }
    }

    let exec_result = exec_handle
        .await
        .map_err(|err| format!("wasm execution task panicked: {err}"))?;

    let end_frame = match exec_result {
        Ok(res) => UdsFrame::InvokeEnd(InvokeEnd {
            invocation_id: start.invocation_id,
            ok: res.exit_code == 0,
            output: res.output,
            fuel_consumed: res.fuel_consumed,
            error_message: if res.exit_code == 0 {
                None
            } else {
                Some(format!("guest exited with code {}", res.exit_code))
            },
        }),
        Err(err) => UdsFrame::InvokeEnd(InvokeEnd {
            invocation_id: start.invocation_id,
            ok: false,
            output: serde_json::Value::Null,
            fuel_consumed: 0,
            error_message: Some(err.to_string()),
        }),
    };

    write_frame(&mut stream, &end_frame)
        .await
        .map_err(|err| format!("write InvokeEnd: {err}"))?;

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use aa_protocol::uds::current_effective_uid;
    use aa_protocol::{BundleId, HostResponse, InvokeStart, TenantId, TraceParent};
    use uuid::Uuid;

    #[tokio::test]
    async fn uds_a_dispatches_wasm_with_host_call_roundtrip() {
        let dir = tempfile::tempdir().unwrap();
        let sock_s = dir.path().join("class-s/uds-a.sock");
        let engine = Arc::new(WasmHostEngine::new().unwrap());

        // Real WAT module that invokes penguin_host::host_call("storage", "ping", "{}")
        // and returns its status code.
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

        let uid = current_effective_uid();
        let sock_clone = sock_s.clone();
        let eng_clone = Arc::clone(&engine);
        let server_task = tokio::spawn(async move {
            let _ = WasmHostServer::serve_class_socket(
                sock_clone,
                BundleClass::Service,
                vec![uid],
                eng_clone,
            )
            .await;
        });

        // Wait briefly for socket bind.
        for _ in 0..20 {
            if sock_s.exists() {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }

        let mut client = UnixStream::connect(&sock_s).await.unwrap();
        let inv_id = Uuid::new_v4();
        let start = UdsFrame::InvokeStart(InvokeStart {
            invocation_id: inv_id,
            bundle_id: BundleId::new_v4(),
            bundle_class: BundleClass::Service,
            hook_name: "ping_hook".to_string(),
            tenant_id: TenantId::new_v4(),
            team_id: None,
            api_version: "v1".to_string(),
            traceparent: TraceParent::generate(),
            module_digest_sha256: digest,
            fuel_limit: 50_000,
            max_memory_bytes: 1024 * 1024,
            payload: serde_json::json!({}),
        });
        write_frame(&mut client, &start).await.unwrap();

        let frame1: UdsFrame = read_frame(&mut client).await.unwrap();
        match frame1 {
            UdsFrame::HostCall(call) => {
                assert_eq!(call.capability, "storage");
                assert_eq!(call.operation, "ping");
                let resp = UdsFrame::HostResponse(HostResponse {
                    call_id: call.call_id,
                    ok: true,
                    status_code: 0,
                    payload: serde_json::json!({"pong": true}),
                    error_message: None,
                });
                write_frame(&mut client, &resp).await.unwrap();
            }
            other => panic!("expected HostCall, got {other:?}"),
        }

        let frame2: UdsFrame = read_frame(&mut client).await.unwrap();
        match frame2 {
            UdsFrame::InvokeEnd(end) => {
                assert_eq!(end.invocation_id, inv_id);
                assert!(end.ok);
                assert!(end.fuel_consumed > 0);
            }
            other => panic!("expected InvokeEnd, got {other:?}"),
        }

        server_task.abort();
    }
}
