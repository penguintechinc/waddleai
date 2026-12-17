//! CLI entrypoint for `svc-assistant-native` (Foundation Container 1).

#![forbid(unsafe_code)]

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

#[derive(Debug, Subcommand)]
enum Command {
    /// Probes `grpc.health.v1.Health/Check` on the local Tonic server and exits 0/1.
    Healthcheck,
    /// Starts the Tonic gRPC server, UDS-B capability server, and Prometheus metrics listener.
    Serve,
}

#[tokio::main]
async fn main() -> ExitCode {
    let mut cli = Cli::parse();
    let _otel_guard = init_observability();

    match cli.command.take().unwrap_or(Command::Serve) {
        Command::Healthcheck => run_healthcheck(&cli.healthcheck_uri).await,
        Command::Serve => run_serve(cli).await,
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

async fn run_serve(cli: Cli) -> ExitCode {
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
    let jwt_secret =
        std::env::var("NATIVE_JWT_SECRET").unwrap_or_else(|_| uuid::Uuid::new_v4().to_string());
    let jwt_issuer = std::env::var("NATIVE_JWT_ISSUER")
        .unwrap_or_else(|_| "https://auth.penguintech.io".to_string());
    let jwt_audience =
        std::env::var("NATIVE_JWT_AUDIENCE").unwrap_or_else(|_| "svc-assistant".to_string());
    let require_spiffe = std::env::var("NATIVE_REQUIRE_SPIFFE_SVID")
        .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
        .unwrap_or(false);

    let service_bundle_id = std::env::var("NATIVE_SERVICE_BUNDLE_ID")
        .ok()
        .and_then(|s| BundleId::parse(&s).ok())
        .unwrap_or_else(BundleId::new_v4);

    let native_secret = std::env::var("BROKER_NATIVE_CALL_SECRET")
        .unwrap_or_else(|_| uuid::Uuid::new_v4().to_string());

    // Spawn UDS-B product capability callback listener.
    let uds_b = Arc::new(UdsBServer::new(UdsBConfig {
        uds_b_socket: cli.uds_b_socket,
        allowed_broker_uids: vec![uid],
        native_call_context_secret: native_secret,
    }));
    tokio::spawn(async move {
        if let Err(err) = uds_b.run().await {
            tracing::error!(error = %err, "UDS-B capability server failed");
        }
    });

    // Spawn raw TCP Prometheus /metrics listener (zero Axum).
    let metrics_clone = Arc::clone(&metrics);
    let metrics_addr = cli.metrics_addr;
    tokio::spawn(async move {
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
            service_bundle_id,
            on_extension_failure: on_ext_failure,
        },
        metrics,
    );

    let interceptor = AuthInterceptor::new(AuthConfig::from_hs256_secret(
        jwt_secret.as_bytes(),
        jwt_issuer,
        jwt_audience,
        require_spiffe,
    ));

    let intercepted = InterceptedService::new(AssistantServiceServer::new(svc), interceptor);

    tracing::info!(addr = %cli.grpc_addr, "svc-assistant-native gRPC server listening");
    if let Err(err) = Server::builder()
        .timeout(Duration::from_secs(30))
        .add_service(health_service)
        .add_service(intercepted)
        .serve(cli.grpc_addr)
        .await
    {
        tracing::error!(error = %err, "gRPC server exited with error");
        return ExitCode::FAILURE;
    }

    ExitCode::SUCCESS
}
