//! CLI entrypoint for `svc-assistant-broker` (Foundation Container 2).

#![forbid(unsafe_code)]

use std::collections::HashMap;
use std::path::{Path, PathBuf};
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

#[derive(Debug, Subcommand, PartialEq, Eq)]
enum Command {
    /// Checks that the broker UDS-C socket exists and is healthy (process-up readiness per Foundation §2).
    Healthcheck,
    /// Starts the broker UDS-C server (default).
    Serve,
}

#[tokio::main]
async fn main() -> ExitCode {
    init_tracing();
    run_cli(Cli::parse()).await
}

fn init_tracing() {
    let _ = tracing_subscriber::fmt()
        .with_env_filter(build_env_filter())
        .try_init();
}

fn build_env_filter() -> EnvFilter {
    EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"))
}

fn exit_code_for_run_result(res: std::io::Result<()>) -> ExitCode {
    match res {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            tracing::error!(error = %err, "broker exited with error");
            ExitCode::FAILURE
        }
    }
}

fn run_healthcheck(uds_c_socket: &Path) -> ExitCode {
    // Per Foundation §2 (architect H10): broker K8s readiness is process-up + UDS-C listening,
    // never dependent on native listening or wasm-host availability.
    if uds_c_socket.exists() {
        ExitCode::SUCCESS
    } else {
        tracing::error!(socket = %uds_c_socket.display(), "broker UDS-C socket missing");
        ExitCode::FAILURE
    }
}

fn build_broker_config(cli: &Cli, uid: u32, secret: String) -> BrokerConfig {
    let allowed_native = parse_uids(cli.allowed_native_uids.as_deref(), uid);
    BrokerConfig {
        uds_c_socket: cli.uds_c_socket.clone(),
        uds_a_class_s_socket: cli.uds_a_class_s_socket.clone(),
        uds_a_class_a_socket: cli.uds_a_class_a_socket.clone(),
        uds_b_native_socket: cli.uds_b_native_socket.clone(),
        allowed_native_uids: allowed_native,
        allowed_wasm_class_s_uids: vec![uid],
        allowed_wasm_class_a_uids: vec![uid],
        native_call_context_secret: secret,
    }
}

fn build_broker_server(config: BrokerConfig) -> Arc<BrokerServer> {
    let grants = Arc::new(GrantCache::new(Arc::new(EmptyGrantSource)));
    let flags = Arc::new(FlagEvaluator::new());
    let verifier = Arc::new(BundleVerifier::new(HashMap::new(), flags));
    let store = Arc::new(InMemoryAssistantStore::new());
    Arc::new(BrokerServer::new(config, grants, verifier, store))
}

async fn run_cli(cli: Cli) -> ExitCode {
    match cli.command.as_ref().unwrap_or(&Command::Serve) {
        Command::Healthcheck => run_healthcheck(&cli.uds_c_socket),
        Command::Serve => {
            let uid = current_effective_uid();
            let secret = std::env::var("BROKER_NATIVE_CALL_SECRET")
                .unwrap_or_else(|_| uuid::Uuid::new_v4().to_string());
            let config = build_broker_config(&cli, uid, secret);
            let server = build_broker_server(config);
            exit_code_for_run_result(server.run().await)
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_uids_and_builds_env_filter() {
        init_tracing();
        let _filter = build_env_filter();
        assert_eq!(exit_code_for_run_result(Ok(())), ExitCode::SUCCESS);
        assert_eq!(
            exit_code_for_run_result(Err(std::io::Error::other("boom"))),
            ExitCode::FAILURE
        );
        assert_eq!(parse_uids(None, 1000), vec![1000]);
        assert_eq!(parse_uids(Some("   "), 1000), vec![1000]);
        assert_eq!(
            parse_uids(Some("1001, 1002, bad, 1003"), 1000),
            vec![1001, 1002, 1003]
        );
    }

    #[test]
    fn parses_cli_flags_and_builds_broker_config() {
        let cli = Cli::try_parse_from([
            "svc-assistant-broker",
            "--uds-c-socket",
            "/tmp/c.sock",
            "--uds-a-class-s-socket",
            "/tmp/a-s.sock",
            "--uds-a-class-a-socket",
            "/tmp/a-a.sock",
            "--uds-b-native-socket",
            "/tmp/b.sock",
            "--allowed-native-uids",
            "2001,2002",
            "healthcheck",
        ])
        .unwrap();

        assert_eq!(cli.command, Some(Command::Healthcheck));
        let cfg = build_broker_config(&cli, 1000, "secret-1".to_string());
        assert_eq!(cfg.uds_c_socket, PathBuf::from("/tmp/c.sock"));
        assert_eq!(cfg.uds_a_class_s_socket, PathBuf::from("/tmp/a-s.sock"));
        assert_eq!(cfg.uds_a_class_a_socket, PathBuf::from("/tmp/a-a.sock"));
        assert_eq!(cfg.uds_b_native_socket, Some(PathBuf::from("/tmp/b.sock")));
        assert_eq!(cfg.allowed_native_uids, vec![2001, 2002]);
        assert_eq!(cfg.allowed_wasm_class_s_uids, vec![1000]);
        assert_eq!(cfg.allowed_wasm_class_a_uids, vec![1000]);
        assert_eq!(cfg.native_call_context_secret, "secret-1");

        let _server = build_broker_server(cfg);
    }

    #[tokio::test]
    async fn run_cli_healthcheck_and_serve_bind_error() {
        let dir = tempfile::tempdir().unwrap();
        let existing = dir.path().join("broker.sock");
        std::fs::write(&existing, b"").unwrap();
        let missing = dir.path().join("missing.sock");

        assert_eq!(run_healthcheck(&existing), ExitCode::SUCCESS);
        assert_eq!(run_healthcheck(&missing), ExitCode::FAILURE);

        let cli_hc_ok = Cli::try_parse_from([
            "svc-assistant-broker",
            "--uds-c-socket",
            existing.to_str().unwrap(),
            "healthcheck",
        ])
        .unwrap();
        assert_eq!(run_cli(cli_hc_ok).await, ExitCode::SUCCESS);

        let cli_hc_fail = Cli::try_parse_from([
            "svc-assistant-broker",
            "--uds-c-socket",
            missing.to_str().unwrap(),
            "healthcheck",
        ])
        .unwrap();
        assert_eq!(run_cli(cli_hc_fail).await, ExitCode::FAILURE);

        // Serve on an unbindable path (/dev/null is not a directory) returns ExitCode::FAILURE.
        let cli_serve_err = Cli::try_parse_from([
            "svc-assistant-broker",
            "--uds-c-socket",
            "/dev/null/impossible/broker.sock",
            "serve",
        ])
        .unwrap();
        assert_eq!(run_cli(cli_serve_err).await, ExitCode::FAILURE);
    }
}
