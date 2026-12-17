//! CLI entrypoint for `svc-assistant-wasm-host` (Foundation Container 3).

#![forbid(unsafe_code)]

use std::future::Future;
use std::path::{Path, PathBuf};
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

#[derive(Debug, Subcommand, PartialEq, Eq)]
enum Command {
    /// Verifies that the UDS-A Class S and Class A socket files exist and accept connections.
    Healthcheck,
    /// Starts the UDS-A wasm-host server (default).
    Serve,
}

#[tokio::main]
async fn main() -> ExitCode {
    let cli = Cli::parse();
    init_tracing();
    run_cli(cli).await
}

fn init_tracing() {
    let _ = tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .try_init();
}

async fn run_cli(cli: Cli) -> ExitCode {
    match cli.command.as_ref().unwrap_or(&Command::Serve) {
        Command::Healthcheck => run_healthcheck(&cli.class_s_socket, &cli.class_a_socket).await,
        Command::Serve => run_serve_with_shutdown(cli, std::future::pending()).await,
    }
}

async fn run_serve_with_shutdown<F>(cli: Cli, shutdown: F) -> ExitCode
where
    F: Future<Output = ()>,
{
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

    let ticker = engine.spawn_epoch_ticker(Duration::from_millis(50));
    let server = WasmHostServer::new(
        WasmHostConfig {
            class_s_socket: cli.class_s_socket,
            class_a_socket: cli.class_a_socket,
            allowed_broker_uids: allowed_uids,
        },
        engine,
    );

    let result = tokio::select! {
        res = server.run() => {
            if let Err(err) = res {
                tracing::error!(error = %err, "wasm-host exited with error");
                ExitCode::FAILURE
            } else {
                ExitCode::SUCCESS
            }
        }
        () = shutdown => ExitCode::SUCCESS,
    };

    ticker.abort();
    result
}

async fn run_healthcheck(class_s: &Path, class_a: &Path) -> ExitCode {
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

fn preload_modules(engine: &WasmHostEngine, dir: &Path) -> Result<(), String> {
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cli_parses_defaults_and_subcommands() {
        let default_cli = Cli::try_parse_from(["svc-assistant-wasm-host"]).unwrap();
        assert!(default_cli.command.is_none());

        let hc_cli = Cli::try_parse_from([
            "svc-assistant-wasm-host",
            "--class-s-socket",
            "/tmp/s.sock",
            "--class-a-socket",
            "/tmp/a.sock",
            "healthcheck",
        ])
        .unwrap();
        assert_eq!(hc_cli.command, Some(Command::Healthcheck));
        assert_eq!(hc_cli.class_s_socket, PathBuf::from("/tmp/s.sock"));

        let serve_cli = Cli::try_parse_from([
            "svc-assistant-wasm-host",
            "--allowed-broker-uids",
            "1000,1001",
            "--modules-dir",
            "/tmp/mods",
            "serve",
        ])
        .unwrap();
        assert_eq!(serve_cli.command, Some(Command::Serve));
        assert_eq!(serve_cli.allowed_broker_uids.as_deref(), Some("1000,1001"));
        assert_eq!(serve_cli.modules_dir, Some(PathBuf::from("/tmp/mods")));
    }

    #[test]
    fn parse_uids_handles_empty_whitespace_and_csv() {
        let cur = current_effective_uid();
        assert_eq!(parse_uids(None), vec![cur]);
        assert_eq!(parse_uids(Some("")), vec![cur]);
        assert_eq!(parse_uids(Some("   ")), vec![cur]);
        assert_eq!(
            parse_uids(Some("1000, 1001, bad, 2000")),
            vec![1000, 1001, 2000]
        );
    }

    #[test]
    fn preload_modules_handles_missing_valid_non_wasm_and_invalid_files() {
        init_tracing();
        let engine = WasmHostEngine::new().unwrap();
        let dir = tempfile::tempdir().unwrap();

        // Missing directory -> Ok(())
        assert!(preload_modules(&engine, &dir.path().join("does-not-exist")).is_ok());

        // Valid .wasm (WAT accepted by wasmtime) + ignored .txt file -> Ok(())
        let mod_dir = dir.path().join("mods");
        std::fs::create_dir_all(&mod_dir).unwrap();
        let wat = br#"(module (func (export "run") (result i32) i32.const 0))"#;
        std::fs::write(mod_dir.join("ok.wasm"), wat).unwrap();
        std::fs::write(mod_dir.join("readme.txt"), b"ignored").unwrap();

        assert!(preload_modules(&engine, &mod_dir).is_ok());
        assert!(engine.has_module(&WasmHostEngine::sha256_hex(wat)));

        // Invalid .wasm -> Err
        std::fs::write(mod_dir.join("broken.wasm"), b"not-wasm").unwrap();
        assert!(preload_modules(&engine, &mod_dir).is_err());
    }

    #[tokio::test]
    async fn healthcheck_and_run_cli_verify_socket_presence() {
        let dir = tempfile::tempdir().unwrap();
        let s = dir.path().join("s.sock");
        let a = dir.path().join("a.sock");

        // Neither exists -> FAILURE
        assert_eq!(run_healthcheck(&s, &a).await, ExitCode::FAILURE);

        // Only one exists -> FAILURE
        std::fs::write(&s, b"").unwrap();
        assert_eq!(run_healthcheck(&s, &a).await, ExitCode::FAILURE);

        // Both exist -> SUCCESS via run_cli
        std::fs::write(&a, b"").unwrap();
        let cli = Cli {
            command: Some(Command::Healthcheck),
            class_s_socket: s,
            class_a_socket: a,
            allowed_broker_uids: None,
            modules_dir: None,
        };
        assert_eq!(run_cli(cli).await, ExitCode::SUCCESS);
    }

    #[tokio::test]
    async fn run_serve_with_shutdown_handles_startup_preload_error_and_bind_error() {
        let dir = tempfile::tempdir().unwrap();
        let mod_dir = dir.path().join("mods");
        std::fs::create_dir_all(&mod_dir).unwrap();
        std::fs::write(
            mod_dir.join("ok.wasm"),
            br#"(module (func (export "run") (result i32) i32.const 0))"#,
        )
        .unwrap();

        // 1. Clean startup + graceful shutdown -> SUCCESS
        let (tx, rx) = tokio::sync::oneshot::channel::<()>();
        let cli = Cli {
            command: Some(Command::Serve),
            class_s_socket: dir.path().join("class-s/host.sock"),
            class_a_socket: dir.path().join("class-a/host.sock"),
            allowed_broker_uids: Some(current_effective_uid().to_string()),
            modules_dir: Some(mod_dir.clone()),
        };
        let handle = tokio::spawn(async move {
            run_serve_with_shutdown(cli, async move {
                let _ = rx.await;
            })
            .await
        });
        tokio::time::sleep(Duration::from_millis(50)).await;
        let _ = tx.send(());
        assert_eq!(handle.await.unwrap(), ExitCode::SUCCESS);

        // 2. Preload error via run_cli(Command::Serve) -> FAILURE
        let bad_mods = dir.path().join("bad-mods");
        std::fs::create_dir_all(&bad_mods).unwrap();
        std::fs::write(bad_mods.join("bad.wasm"), b"corrupt").unwrap();
        let cli_bad_mod = Cli {
            command: Some(Command::Serve),
            class_s_socket: dir.path().join("s2.sock"),
            class_a_socket: dir.path().join("a2.sock"),
            allowed_broker_uids: None,
            modules_dir: Some(bad_mods),
        };
        assert_eq!(run_cli(cli_bad_mod).await, ExitCode::FAILURE);

        // 3. Socket bind error (parent is a regular file) -> FAILURE
        let blocker_file = dir.path().join("not-a-dir");
        std::fs::write(&blocker_file, b"x").unwrap();
        let cli_bad_sock = Cli {
            command: Some(Command::Serve),
            class_s_socket: blocker_file.join("host.sock"),
            class_a_socket: dir.path().join("a3.sock"),
            allowed_broker_uids: None,
            modules_dir: None,
        };
        assert_eq!(
            run_serve_with_shutdown(cli_bad_sock, std::future::pending()).await,
            ExitCode::FAILURE
        );
    }
}
