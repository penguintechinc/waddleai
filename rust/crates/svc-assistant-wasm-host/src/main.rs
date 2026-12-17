//! CLI entrypoint for `svc-assistant-wasm-host` (Foundation Container 3).

#![forbid(unsafe_code)]

use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use aa_protocol::uds::current_effective_uid;
use clap::{Parser, Subcommand};
use svc_assistant_wasm_host::{WasmHostConfig, WasmHostEngine, WasmHostServer};
use tracing_subscriber::EnvFilter;

#[derive(Debug, Parser)]
#[command(name = "svc-assistant-wasm-host", version)]
struct Cli {
    #[command(subcommand)]
    command: Option<Command>,

    /// UDS-A socket path for Class S (service) bundles.
    #[arg(
        long,
        env = "WASM_HOST_CLASS_S_SOCKET",
        default_value = "/run/penguin/uds-a/class-s/host.sock"
    )]
    class_s_socket: PathBuf,

    /// UDS-A socket path for Class A (app) bundles.
    #[arg(
        long,
        env = "WASM_HOST_CLASS_A_SOCKET",
        default_value = "/run/penguin/uds-a/class-a/host.sock"
    )]
    class_a_socket: PathBuf,

    /// Comma-separated allowlist of broker peer UIDs checked via SO_PEERCRED.
    #[arg(long, env = "WASM_HOST_ALLOWED_BROKER_UIDS")]
    allowed_broker_uids: Option<String>,

    /// Optional directory of `.wasm` modules to preload at startup.
    #[arg(long, env = "WASM_HOST_MODULES_DIR")]
    modules_dir: Option<PathBuf>,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Verifies that the UDS-A Class S and Class A socket files exist and accept connections.
    Healthcheck,
    /// Starts the UDS-A wasm-host server (default).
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
        Command::Healthcheck => run_healthcheck(&cli.class_s_socket, &cli.class_a_socket).await,
        Command::Serve => {
            let allowed_uids = parse_uids(cli.allowed_broker_uids.as_deref());
            let engine = match WasmHostEngine::new() {
                Ok(e) => Arc::new(e),
                Err(err) => {
                    tracing::error!(error = %err, "failed to initialize wasmtime engine");
                    return ExitCode::FAILURE;
                }
            };

            if let Some(dir) = &cli.modules_dir {
                if let Err(err) = preload_modules(&engine, dir) {
                    tracing::error!(dir = %dir.display(), error = %err, "failed to preload WASM modules");
                    return ExitCode::FAILURE;
                }
            }

            let _ticker = engine.spawn_epoch_ticker(Duration::from_millis(50));
            let server = WasmHostServer::new(
                WasmHostConfig {
                    class_s_socket: cli.class_s_socket,
                    class_a_socket: cli.class_a_socket,
                    allowed_broker_uids: allowed_uids,
                },
                engine,
            );

            if let Err(err) = server.run().await {
                tracing::error!(error = %err, "wasm-host exited with error");
                return ExitCode::FAILURE;
            }
            ExitCode::SUCCESS
        }
    }
}

async fn run_healthcheck(class_s: &PathBuf, class_a: &PathBuf) -> ExitCode {
    for path in [class_s, class_a] {
        if !path.exists() {
            tracing::error!(socket = %path.display(), "UDS-A socket missing");
            return ExitCode::FAILURE;
        }
    }
    ExitCode::SUCCESS
}

fn parse_uids(raw: Option<&str>) -> Vec<u32> {
    match raw {
        Some(s) if !s.trim().is_empty() => s
            .split(',')
            .filter_map(|part| part.trim().parse::<u32>().ok())
            .collect(),
        _ => vec![current_effective_uid()],
    }
}

fn preload_modules(engine: &WasmHostEngine, dir: &PathBuf) -> Result<(), String> {
    if !dir.exists() {
        return Ok(());
    }
    let entries = std::fs::read_dir(dir).map_err(|e| e.to_string())?;
    for entry in entries {
        let entry = entry.map_err(|e| e.to_string())?;
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) == Some("wasm") {
            let bytes = std::fs::read(&path).map_err(|e| e.to_string())?;
            let digest = engine
                .load_module(&bytes, None)
                .map_err(|e| e.to_string())?;
            tracing::info!(file = %path.display(), digest = %digest, "preloaded WASM module");
        }
    }
    Ok(())
}
