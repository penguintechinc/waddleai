//! CLI entrypoint for `svc-assistant-native` (Foundation Container 1).

#![forbid(unsafe_code)]

use std::future::Future;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use aa_protocol::pb::waddleai::assistant::v1::assistant_service_server::AssistantServiceServer;
use aa_protocol::uds::current_effective_uid;
use aa_protocol::{BundleId, OnExtensionFailure};
use clap::{Parser, Subcommand};
use svc_assistant_native::{
    init_observability, serve_prometheus_metrics, AssistantGrpcService, AuthConfig,
    AuthInterceptor, NativeMetrics, NativeServiceConfig, UdsBConfig, UdsBServer,
};
use tokio::net::TcpListener;
use tokio_stream::wrappers::TcpListenerStream;
use tonic::service::interceptor::InterceptedService;
use tonic::transport::Server;
use tonic_health::pb::health_client::HealthClient;
use tonic_health::pb::HealthCheckRequest;

#[derive(Debug, Parser)]
#[command(name = "svc-assistant-native", version)]
struct Cli {
    #[command(subcommand)]
    command: Option<Command>,

    /// gRPC listen address for AssistantService and grpc.health.v1.
    #[arg(long, env = "NATIVE_GRPC_ADDR", default_value = "0.0.0.0:50051")]
    grpc_addr: SocketAddr,

    /// Prometheus metrics listen address (raw TCP HTTP/1.1, zero Axum).
    #[arg(long, env = "NATIVE_METRICS_ADDR", default_value = "0.0.0.0:9090")]
    metrics_addr: SocketAddr,

    /// UDS-C socket path to dial broker.
    #[arg(
        long,
        env = "NATIVE_BROKER_UDS_C_SOCKET",
        default_value = "/run/penguin/uds-c/broker.sock"
    )]
    broker_uds_c_socket: PathBuf,

    /// UDS-B socket path where native listens for broker product capability callbacks.
    #[arg(
        long,
        env = "NATIVE_UDS_B_SOCKET",
        default_value = "/run/penguin/uds-b/native.sock"
    )]
    uds_b_socket: PathBuf,

    /// Hook failure policy when extension host/broker is unavailable (`closed` or `open`).
    #[arg(long, env = "NATIVE_ON_EXTENSION_FAILURE", default_value = "closed")]
    on_extension_failure: String,

    /// gRPC healthcheck target URI used by `healthcheck` subcommand.
    #[arg(
        long,
        env = "NATIVE_HEALTHCHECK_URI",
        default_value = "http://127.0.0.1:50051"
    )]
    healthcheck_uri: String,
}

#[derive(Debug, Subcommand, PartialEq, Eq)]
enum Command {
    /// Probes `grpc.health.v1.Health/Check` on the local Tonic server and exits 0/1.
    Healthcheck,
    /// Starts the Tonic gRPC server, UDS-B capability server, and Prometheus metrics listener.
    Serve,
}

#[derive(Debug, Clone)]
struct EnvConfig {
    jwt_secret: String,
    jwt_issuer: String,
    jwt_audience: String,
    require_spiffe: bool,
    service_bundle_id: BundleId,
    native_secret: String,
}

impl EnvConfig {
    fn from_env() -> Self {
        Self::from_lookup(|k| std::env::var(k).ok())
    }

    fn from_lookup(lookup: impl Fn(&str) -> Option<String>) -> Self {
        let jwt_secret =
            lookup("NATIVE_JWT_SECRET").unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
        let jwt_issuer = lookup("NATIVE_JWT_ISSUER")
            .unwrap_or_else(|| "https://auth.penguintech.io".to_string());
        let jwt_audience =
            lookup("NATIVE_JWT_AUDIENCE").unwrap_or_else(|| "svc-assistant".to_string());
        let require_spiffe = lookup("NATIVE_REQUIRE_SPIFFE_SVID")
            .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
            .unwrap_or(false);
        let service_bundle_id = lookup("NATIVE_SERVICE_BUNDLE_ID")
            .and_then(|s| BundleId::parse(&s).ok())
            .unwrap_or_else(BundleId::new_v4);
        let native_secret =
            lookup("BROKER_NATIVE_CALL_SECRET").unwrap_or_else(|| uuid::Uuid::new_v4().to_string());

        Self {
            jwt_secret,
            jwt_issuer,
            jwt_audience,
            require_spiffe,
            service_bundle_id,
            native_secret,
        }
    }
}

#[tokio::main]
async fn main() -> ExitCode {
    let cli = Cli::parse();
    let _otel_guard = init_observability();
    run_cli(cli).await
}

async fn run_cli(mut cli: Cli) -> ExitCode {
    match cli.command.take().unwrap_or(Command::Serve) {
        Command::Healthcheck => run_healthcheck(&cli.healthcheck_uri).await,
        Command::Serve => {
            run_serve_with_shutdown(cli, EnvConfig::from_env(), std::future::pending()).await
        }
    }
}

async fn run_healthcheck(uri: &str) -> ExitCode {
    let endpoint = match tonic::transport::Endpoint::from_shared(uri.to_string()) {
        Ok(ep) => ep,
        Err(err) => {
            tracing::error!(uri = %uri, error = %err, "invalid gRPC healthcheck URI");
            return ExitCode::FAILURE;
        }
    };
    let channel = match endpoint.connect().await {
        Ok(ch) => ch,
        Err(err) => {
            tracing::error!(uri = %uri, error = %err, "gRPC healthcheck connect failed");
            return ExitCode::FAILURE;
        }
    };
    let mut client = HealthClient::new(channel);
    let req = HealthCheckRequest {
        service: "waddleai.assistant.v1.AssistantService".to_string(),
    };
    match client.check(req).await {
        Ok(resp) if resp.get_ref().status == 1 => ExitCode::SUCCESS, // SERVING = 1
        Ok(resp) => {
            tracing::error!(
                status = resp.into_inner().status,
                "gRPC healthcheck NOT_SERVING"
            );
            ExitCode::FAILURE
        }
        Err(err) => {
            tracing::error!(error = %err, "gRPC healthcheck RPC failed");
            ExitCode::FAILURE
        }
    }
}

async fn run_serve_with_shutdown<F>(cli: Cli, env_cfg: EnvConfig, shutdown: F) -> ExitCode
where
    F: Future<Output = ()>,
{
    let metrics = match NativeMetrics::new() {
        Ok(m) => Arc::new(m),
        Err(err) => {
            tracing::error!(error = %err, "failed to initialize Prometheus metrics");
            return ExitCode::FAILURE;
        }
    };

    let on_ext_failure = cli
        .on_extension_failure
        .parse::<OnExtensionFailure>()
        .unwrap_or(OnExtensionFailure::Closed);

    let uid = current_effective_uid();

    let listener = match TcpListener::bind(cli.grpc_addr).await {
        Ok(l) => l,
        Err(err) => {
            tracing::error!(addr = %cli.grpc_addr, error = %err, "failed to bind gRPC listener");
            return ExitCode::FAILURE;
        }
    };

    // Spawn UDS-B product capability callback listener.
    let uds_b = Arc::new(UdsBServer::new(UdsBConfig {
        uds_b_socket: cli.uds_b_socket,
        allowed_broker_uids: vec![uid],
        native_call_context_secret: env_cfg.native_secret,
    }));
    let uds_b_task = tokio::spawn(async move {
        if let Err(err) = uds_b.run().await {
            tracing::error!(error = %err, "UDS-B capability server failed");
        }
    });

    // Spawn raw TCP Prometheus /metrics listener (zero Axum).
    let metrics_clone = Arc::clone(&metrics);
    let metrics_addr = cli.metrics_addr;
    let metrics_task = tokio::spawn(async move {
        if let Err(err) = serve_prometheus_metrics(metrics_addr, metrics_clone).await {
            tracing::error!(error = %err, "Prometheus metrics listener failed");
        }
    });

    // Independent readiness from wasm-host (Foundation P9): AssistantService is SERVING immediately.
    let (health_reporter, health_service) = tonic_health::server::health_reporter();
    health_reporter
        .set_serving::<AssistantServiceServer<AssistantGrpcService>>()
        .await;

    let svc = AssistantGrpcService::new(
        NativeServiceConfig {
            broker_uds_c_socket: cli.broker_uds_c_socket,
            allowed_broker_uids: vec![uid],
            service_bundle_id: env_cfg.service_bundle_id,
            on_extension_failure: on_ext_failure,
        },
        metrics,
    );

    let interceptor = AuthInterceptor::new(AuthConfig::from_hs256_secret(
        env_cfg.jwt_secret.as_bytes(),
        env_cfg.jwt_issuer,
        env_cfg.jwt_audience,
        env_cfg.require_spiffe,
    ));

    let intercepted = InterceptedService::new(AssistantServiceServer::new(svc), interceptor);

    tracing::info!(addr = %cli.grpc_addr, "svc-assistant-native gRPC server listening");
    let serve_result = Server::builder()
        .timeout(Duration::from_secs(30))
        .add_service(health_service)
        .add_service(intercepted)
        .serve_with_incoming_shutdown(TcpListenerStream::new(listener), shutdown)
        .await;

    uds_b_task.abort();
    metrics_task.abort();

    if let Err(err) = serve_result {
        tracing::error!(error = %err, "gRPC server exited with error");
        return ExitCode::FAILURE;
    }

    ExitCode::SUCCESS
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    #[test]
    fn cli_parses_defaults_and_subcommands() {
        let cli_default = Cli::try_parse_from(["svc-assistant-native"]).unwrap();
        assert!(cli_default.command.is_none());
        assert_eq!(cli_default.on_extension_failure, "closed");

        let cli_hc = Cli::try_parse_from([
            "svc-assistant-native",
            "--healthcheck-uri",
            "http://127.0.0.1:50055",
            "healthcheck",
        ])
        .unwrap();
        assert_eq!(cli_hc.command, Some(Command::Healthcheck));
        assert_eq!(cli_hc.healthcheck_uri, "http://127.0.0.1:50055");

        let cli_serve = Cli::try_parse_from([
            "svc-assistant-native",
            "--on-extension-failure",
            "open",
            "serve",
        ])
        .unwrap();
        assert_eq!(cli_serve.command, Some(Command::Serve));
        assert_eq!(cli_serve.on_extension_failure, "open");
    }

    #[test]
    fn env_config_reads_overrides_and_defaults() {
        let defaults = EnvConfig::from_lookup(|_| None);
        assert_eq!(defaults.jwt_issuer, "https://auth.penguintech.io");
        assert_eq!(defaults.jwt_audience, "svc-assistant");
        assert!(!defaults.require_spiffe);
        assert!(!defaults.jwt_secret.is_empty());
        assert!(!defaults.native_secret.is_empty());

        let bundle = BundleId::new_v4();
        let map = HashMap::from([
            ("NATIVE_JWT_SECRET", "s3cr3t".to_string()),
            ("NATIVE_JWT_ISSUER", "https://iss.local".to_string()),
            ("NATIVE_JWT_AUDIENCE", "aud-local".to_string()),
            ("NATIVE_REQUIRE_SPIFFE_SVID", "true".to_string()),
            ("NATIVE_SERVICE_BUNDLE_ID", bundle.to_string()),
            ("BROKER_NATIVE_CALL_SECRET", "native-sec".to_string()),
        ]);
        let custom = EnvConfig::from_lookup(|k| map.get(k).cloned());
        assert_eq!(custom.jwt_secret, "s3cr3t");
        assert_eq!(custom.jwt_issuer, "https://iss.local");
        assert_eq!(custom.jwt_audience, "aud-local");
        assert!(custom.require_spiffe);
        assert_eq!(custom.service_bundle_id, bundle);
        assert_eq!(custom.native_secret, "native-sec");

        let _ = EnvConfig::from_env();
    }

    #[tokio::test]
    async fn healthcheck_covers_invalid_uri_connect_fail_serving_not_serving_and_rpc_error() {
        // 1. Invalid URI
        assert_eq!(run_healthcheck("http://[::1").await, ExitCode::FAILURE);

        // 2. Unreachable port
        let dead_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let dead_addr = dead_listener.local_addr().unwrap();
        drop(dead_listener);
        assert_eq!(
            run_healthcheck(&format!("http://{dead_addr}")).await,
            ExitCode::FAILURE
        );

        // 3. SERVING -> SUCCESS, then NOT_SERVING -> FAILURE
        let (health_reporter, health_service) = tonic_health::server::health_reporter();
        health_reporter
            .set_serving::<AssistantServiceServer<AssistantGrpcService>>()
            .await;

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let srv_task = tokio::spawn(async move {
            let _ = Server::builder()
                .add_service(health_service)
                .serve_with_incoming(TcpListenerStream::new(listener))
                .await;
        });

        let uri = format!("http://{addr}");
        let cli_hc = Cli::try_parse_from([
            "svc-assistant-native",
            "--healthcheck-uri",
            &uri,
            "healthcheck",
        ])
        .unwrap();
        assert_eq!(run_cli(cli_hc).await, ExitCode::SUCCESS);

        health_reporter
            .set_not_serving::<AssistantServiceServer<AssistantGrpcService>>()
            .await;
        assert_eq!(run_healthcheck(&uri).await, ExitCode::FAILURE);

        srv_task.abort();

        // 4. RPC error (server without health service -> UNIMPLEMENTED)
        let listener2 = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr2 = listener2.local_addr().unwrap();
        let metrics = Arc::new(NativeMetrics::new().unwrap());
        let dummy_svc = AssistantGrpcService::new(
            NativeServiceConfig {
                broker_uds_c_socket: PathBuf::from("/tmp/none.sock"),
                allowed_broker_uids: vec![],
                service_bundle_id: BundleId::new_v4(),
                on_extension_failure: OnExtensionFailure::Closed,
            },
            metrics,
        );
        let srv_task2 = tokio::spawn(async move {
            let _ = Server::builder()
                .add_service(AssistantServiceServer::new(dummy_svc))
                .serve_with_incoming(TcpListenerStream::new(listener2))
                .await;
        });
        assert_eq!(
            run_healthcheck(&format!("http://{addr2}")).await,
            ExitCode::FAILURE
        );
        srv_task2.abort();
    }

    #[tokio::test]
    async fn run_serve_with_shutdown_starts_and_handles_bind_failure() {
        let dir = tempfile::tempdir().unwrap();
        let cli = Cli {
            command: Some(Command::Serve),
            grpc_addr: "127.0.0.1:0".parse().unwrap(),
            metrics_addr: "127.0.0.1:0".parse().unwrap(),
            broker_uds_c_socket: dir.path().join("broker.sock"),
            uds_b_socket: dir.path().join("native.sock"),
            on_extension_failure: "open".to_string(),
            healthcheck_uri: "http://127.0.0.1:50051".to_string(),
        };
        let (tx, rx) = tokio::sync::oneshot::channel::<()>();
        let env_cfg = EnvConfig::from_lookup(|_| None);
        let handle = tokio::spawn(async move {
            run_serve_with_shutdown(cli, env_cfg, async move {
                let _ = rx.await;
            })
            .await
        });
        tokio::time::sleep(Duration::from_millis(50)).await;
        let _ = tx.send(());
        assert_eq!(handle.await.unwrap(), ExitCode::SUCCESS);

        // Bind failure when grpc_addr is already occupied.
        let occupied = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let occupied_addr = occupied.local_addr().unwrap();
        let cli_fail = Cli {
            command: Some(Command::Serve),
            grpc_addr: occupied_addr,
            metrics_addr: "127.0.0.1:0".parse().unwrap(),
            broker_uds_c_socket: dir.path().join("broker.sock"),
            uds_b_socket: dir.path().join("native2.sock"),
            on_extension_failure: "closed".to_string(),
            healthcheck_uri: "http://127.0.0.1:50051".to_string(),
        };
        assert_eq!(
            run_serve_with_shutdown(cli_fail, EnvConfig::from_lookup(|_| None), async {}).await,
            ExitCode::FAILURE
        );

        // Background UDS-B and metrics listener errors are logged without crashing gRPC server.
        let blocker = dir.path().join("not-a-dir");
        std::fs::write(&blocker, b"x").unwrap();
        let cli_bg_err = Cli {
            command: Some(Command::Serve),
            grpc_addr: "127.0.0.1:0".parse().unwrap(),
            metrics_addr: occupied_addr,
            broker_uds_c_socket: dir.path().join("broker.sock"),
            uds_b_socket: blocker.join("native.sock"),
            on_extension_failure: "closed".to_string(),
            healthcheck_uri: "http://127.0.0.1:50051".to_string(),
        };
        let (tx2, rx2) = tokio::sync::oneshot::channel::<()>();
        let h2 = tokio::spawn(async move {
            run_serve_with_shutdown(cli_bg_err, EnvConfig::from_lookup(|_| None), async move {
                let _ = rx2.await;
            })
            .await
        });
        tokio::time::sleep(Duration::from_millis(50)).await;
        let _ = tx2.send(());
        assert_eq!(h2.await.unwrap(), ExitCode::SUCCESS);
    }
}
