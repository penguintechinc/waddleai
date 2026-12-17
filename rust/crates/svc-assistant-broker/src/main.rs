//! CLI entrypoint for `svc-assistant-broker` (Foundation Container 2).

#![forbid(unsafe_code)]

use std::collections::HashMap;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;

use aa_protocol::uds::current_effective_uid;
use aa_protocol::FlagEvaluator;
use clap::{Parser, Subcommand};
use svc_assistant_broker::grants::EmptyGrantSource;
use svc_assistant_broker::{
    BrokerConfig, BrokerServer, BundleVerifier, GrantCache, InMemoryAssistantStore,
};
use tracing_subscriber::EnvFilter;

#[derive(Debug, Parser)]
#[command(name = "svc-assistant-broker", version)]
struct Cli {
    #[command(subcommand)]
    command: Option<Command>,

    /// UDS-C socket path where broker listens for native calls.
    #[arg(
        long,
        env = "BROKER_UDS_C_SOCKET",
        default_value = "/run/penguin/uds-c/broker.sock"
    )]
    uds_c_socket: PathBuf,

    /// UDS-A Class S socket path on wasm-host.
    #[arg(
        long,
        env = "BROKER_UDS_A_CLASS_S_SOCKET",
        default_value = "/run/penguin/uds-a/class-s/host.sock"
    )]
    uds_a_class_s_socket: PathBuf,

    /// UDS-A Class A socket path on wasm-host.
    #[arg(
        long,
        env = "BROKER_UDS_A_CLASS_A_SOCKET",
        default_value = "/run/penguin/uds-a/class-a/host.sock"
    )]
    uds_a_class_a_socket: PathBuf,

    /// Optional UDS-B socket path on native for product capability callbacks.
    #[arg(long, env = "BROKER_UDS_B_NATIVE_SOCKET")]
    uds_b_native_socket: Option<PathBuf>,

    /// Comma-separated allowed peer UIDs for UDS-C (native container UID).
    #[arg(long, env = "BROKER_ALLOWED_NATIVE_UIDS")]
    allowed_native_uids: Option<String>,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Checks that the broker UDS-C socket exists and is healthy (process-up readiness per Foundation §2).
    Healthcheck,
    /// Starts the broker UDS-C server (default).
    Serve,
}

#[tokio::main]
async fn main() -> ExitCode {
    let cli = Cli::parse();

    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .init();

    match cli.command.unwrap_or(Command::Serve) {
        Command::Healthcheck => {
            // Per Foundation §2 (architect H10): broker K8s readiness is process-up + UDS-C listening,
            // never dependent on native listening or wasm-host availability.
            if cli.uds_c_socket.exists() {
                ExitCode::SUCCESS
            } else {
                tracing::error!(socket = %cli.uds_c_socket.display(), "broker UDS-C socket missing");
                ExitCode::FAILURE
            }
        }
        Command::Serve => {
            let uid = current_effective_uid();
            let allowed_native = parse_uids(cli.allowed_native_uids.as_deref(), uid);
            let grants = Arc::new(GrantCache::new(Arc::new(EmptyGrantSource)));
            let flags = Arc::new(FlagEvaluator::new());
            let verifier = Arc::new(BundleVerifier::new(HashMap::new(), flags));
            let store = Arc::new(InMemoryAssistantStore::new());
            let secret = std::env::var("BROKER_NATIVE_CALL_SECRET")
                .unwrap_or_else(|_| uuid::Uuid::new_v4().to_string());

            let server = Arc::new(BrokerServer::new(
                BrokerConfig {
                    uds_c_socket: cli.uds_c_socket,
                    uds_a_class_s_socket: cli.uds_a_class_s_socket,
                    uds_a_class_a_socket: cli.uds_a_class_a_socket,
                    uds_b_native_socket: cli.uds_b_native_socket,
                    allowed_native_uids: allowed_native,
                    allowed_wasm_class_s_uids: vec![uid],
                    allowed_wasm_class_a_uids: vec![uid],
                    native_call_context_secret: secret,
                },
                grants,
                verifier,
                store,
            ));

            if let Err(err) = server.run().await {
                tracing::error!(error = %err, "broker exited with error");
                return ExitCode::FAILURE;
            }
            ExitCode::SUCCESS
        }
    }
}

fn parse_uids(raw: Option<&str>, default_uid: u32) -> Vec<u32> {
    match raw {
        Some(s) if !s.trim().is_empty() => s
            .split(',')
            .filter_map(|part| part.trim().parse::<u32>().ok())
            .collect(),
        _ => vec![default_uid],
    }
}
