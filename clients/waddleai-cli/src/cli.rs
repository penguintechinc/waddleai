//! `clap` subcommand tree + dispatch. Every arm is a thin call into
//! [`crate::api_client`]/[`crate::auth`]/[`crate::mcp_shim`] -- no business
//! logic lives here (plan §11.2).

use std::path::PathBuf;

use clap::{Parser, Subcommand};
use serde::Serialize;

use crate::api_client::ApiClient;
use crate::browser::BrowserOpener;
use crate::error::{CliError, Result};
use crate::token_store::{mask_token, TokenStore};

const ENV_API_KEY: &str = "WADDLEAI_API_KEY";

#[derive(Debug, Parser)]
#[command(
    name = "waddleai",
    version = env!("WADDLEAI_VERSION"),
    about = "WaddleAI CLI -- thin client over /api/v1, /v1, and /mcp"
)]
pub struct Cli {
    /// Override the deployment URL. Falls back to $WADDLEAI_API_URL, then
    /// the saved config, then http://localhost:8000.
    #[arg(long, global = true)]
    pub api_url: Option<String>,

    #[command(subcommand)]
    pub command: Command,
}

#[derive(Debug, Subcommand)]
pub enum Command {
    /// Run the stdio MCP shim -- bridges stdin/stdout to this deployment's
    /// /mcp streamable-HTTP endpoint. Used as an MCP client's `command`.
    Mcp,
    /// Log in. Defaults to browser OAuth2 (Authorization Code + PKCE);
    /// --basic uses username/password against /api/v1/auth/login.
    Login {
        #[arg(long)]
        basic: bool,
        #[arg(long)]
        username: Option<String>,
    },
    /// Clear the stored session.
    Logout,
    /// Inspect or update the current authenticated session/account.
    Auth {
        #[command(subcommand)]
        action: AuthCommand,
    },
    /// Start the per-user account-linking flow for a registered external
    /// MCP endpoint (opens a browser to complete OAuth2 against it).
    Link {
        /// The mcp_endpoints.id of the endpoint to link.
        endpoint_id: String,
    },
    /// Virtual key management (defaults to listing your keys).
    Keys {
        #[command(subcommand)]
        action: Option<crate::keys::KeysCommand>,
    },
    /// Token usage, cost, and cache statistics (defaults to summary).
    Usage {
        #[arg(long, default_value_t = 30)]
        days: u32,
        #[command(subcommand)]
        action: Option<crate::usage::UsageCommand>,
    },
    /// List models available to your key.
    Models,
    /// Knowledge base operations.
    Knowledge {
        #[command(subcommand)]
        action: crate::knowledge::KnowledgeCommand,
    },
    /// External MCP endpoints, managed MCP servers, and OpenCode config.
    Integrations {
        #[command(subcommand)]
        action: crate::integrations::IntegrationsCommand,
    },
    /// Inference fleet operations.
    Fleet {
        #[command(subcommand)]
        action: FleetCommand,
    },
    /// LLM provider and credential management.
    Providers {
        #[command(subcommand)]
        action: crate::providers::ProvidersCommand,
    },
    /// User management and GDPR/DSAR export/erase.
    Users {
        #[command(subcommand)]
        action: crate::users::UsersCommand,
    },
    /// Organization management.
    Orgs {
        #[command(subcommand)]
        action: crate::orgs::OrgsCommand,
    },
    /// Team and membership management.
    Teams {
        #[command(subcommand)]
        action: crate::teams::TeamsCommand,
    },
    /// User, org, and key quota management.
    Quotas {
        #[command(subcommand)]
        action: crate::quotas::QuotasCommand,
    },
    /// Pooled credit quota management.
    PooledQuota {
        #[command(subcommand)]
        action: crate::quotas::PooledQuotaCommand,
    },
    /// Smart routing policies, assignments, rules, aliases, access policies, and decisions.
    Routing {
        #[command(subcommand)]
        action: crate::routing::RoutingCommand,
    },
    /// Security policies and bypass grants.
    SecurityPolicies {
        #[command(subcommand)]
        action: crate::security_policies::SecurityPoliciesCommand,
    },
    /// Hook rules, denylist, configs, metrics, and policy.
    Hooks {
        #[command(subcommand)]
        action: crate::hooks::HooksCommand,
    },
    /// Memory, RAG, embedding, and scoping configuration.
    Memory {
        #[command(subcommand)]
        action: crate::memory::MemoryCommand,
    },
    /// Prompt/response cache configurations.
    CacheConfigs {
        #[command(subcommand)]
        action: crate::cache_configs::CacheConfigsCommand,
    },
    /// Ollama deployments, lifecycle, exports, and model assignments.
    Ollama {
        #[command(subcommand)]
        action: crate::ollama::OllamaCommand,
    },
    /// Cilium network policy status and reconciliation.
    Cilium {
        #[command(subcommand)]
        action: crate::cilium::CiliumCommand,
    },
    /// System-level signing key rotation and proxy key revocation.
    System {
        #[command(subcommand)]
        action: crate::system::SystemCommand,
    },
    /// Render a safe, default-disabled MCP configuration for a coding harness.
    Harness {
        #[command(subcommand)]
        action: HarnessCommand,
    },
    /// Validate a DAC manifest. Applying requires the exact plan id from a dry run.
    Apply {
        #[arg(short, long)]
        file: PathBuf,
        /// Apply a previously reviewed plan. Without this, the command is dry-run only.
        #[arg(long)]
        confirm: Option<String>,
    },
    /// Configure and inspect the bundled OpenShell server and client bootstrap profile.
    Openshell {
        #[command(subcommand)]
        action: crate::openshell::OpenShellCommand,
    },
    /// Launch a coding agent inside an OpenShell sandbox (alias for `waddleai openshell sandbox`).
    Sandbox(Box<crate::openshell::OpenShellSandboxArgs>),
}

#[derive(Debug, Subcommand)]
pub enum AuthCommand {
    /// Get current authenticated user profile (/api/v1/auth/me).
    Me,
    /// Verify the current bearer token (/api/v1/auth/verify).
    Verify,
    /// Change the current user's password (/api/v1/auth/change-password).
    ChangePassword {
        #[arg(long)]
        current_password: Option<String>,
        #[arg(long)]
        new_password: Option<String>,
    },
}

#[derive(Debug, Subcommand)]
pub enum FleetCommand {
    /// Show inference fleet backend status (or health for --backend-id).
    Status {
        #[arg(long)]
        backend_id: Option<i64>,
    },
    /// Manage registered inference fleet backends.
    Backends {
        #[command(subcommand)]
        action: crate::fleet::BackendsCommand,
    },
    /// Fleet savings report.
    Savings {
        #[arg(long)]
        since: Option<String>,
        #[arg(long)]
        kind: Option<String>,
    },
    /// Fleet virtual-price chargeback report.
    Chargeback {
        #[arg(long)]
        since: Option<String>,
        #[arg(long)]
        team_id: Option<i64>,
        #[arg(long)]
        deployment_id: Option<i64>,
        #[arg(long)]
        kind: Option<String>,
    },
    /// Fleet price suggestion.
    PriceSuggestion {
        #[arg(long)]
        comparison_model: Option<String>,
        #[arg(long)]
        kind: Option<String>,
    },
    /// Fleet model weight operations.
    Models {
        #[command(subcommand)]
        action: crate::fleet::FleetModelsCommand,
    },
    /// GPU Fleet: vLLM on Ray inventory, fit check and deployments.
    Vllm {
        #[command(subcommand)]
        action: crate::vllm::VllmCommand,
    },
    /// GPU Fleet: llama.cpp deployments, including multi-node RPC.
    Llamacpp {
        #[command(subcommand)]
        action: crate::llamacpp::LlamaCppCommand,
    },
    /// GPU Fleet cluster keys: list and rotate (values are never shown).
    Secrets {
        #[command(subcommand)]
        action: crate::secrets::SecretsCommand,
    },
}

#[derive(Debug, Subcommand)]
pub enum HarnessCommand {
    /// Preview a WaddleAI MCP configuration fragment, or write it to a new explicit path.
    Sync {
        /// Write the fragment to this new file. Existing files are never overwritten.
        #[arg(long)]
        output: Option<PathBuf>,
    },
}

fn print_json(value: &impl Serialize) -> Result<()> {
    let pretty = serde_json::to_string_pretty(value)?;
    println!("{pretty}");
    Ok(())
}

/// Resolves a bearer token for an authenticated command: `WADDLEAI_API_KEY`
/// env var takes precedence (headless/CI/MCP-client-config use), else the
/// stored login session (refreshed ahead of expiry as needed).
async fn resolve_token(api_url: &str, store: &dyn TokenStore) -> Result<String> {
    if let Ok(key) = std::env::var(ENV_API_KEY) {
        if !key.trim().is_empty() {
            return Ok(key);
        }
    }
    crate::auth::ensure_valid_token(api_url, store).await
}

async fn authed_client(api_url: &str, store: &dyn TokenStore) -> Result<ApiClient> {
    let token = resolve_token(api_url, store).await?;
    ApiClient::new(api_url, Some(token))
}

/// Dispatches a parsed [`Cli`] to the matching command implementation.
/// `store` and `opener` are injected (not constructed here) so tests can
/// substitute an in-memory fake token store and a recording (never a real)
/// browser opener -- see [`crate::token_store::test_support`] and
/// [`crate::browser::test_support`].
pub async fn run(cli: Cli, store: &dyn TokenStore, opener: &dyn BrowserOpener) -> Result<()> {
    let api_url = crate::config::resolve_api_url(cli.api_url.as_deref())?;

    match cli.command {
        Command::Mcp => cmd_mcp(&api_url, store).await,
        Command::Login { basic, username } => {
            cmd_login(&api_url, basic, username, store, opener).await
        }
        Command::Logout => crate::auth::logout(&api_url, store).await,
        Command::Auth { action } => cmd_auth(&api_url, action, store).await,
        Command::Link { endpoint_id } => cmd_link(&api_url, &endpoint_id, store, opener).await,
        Command::Keys { action } => match action {
            None => cmd_keys(&api_url, store).await,
            Some(action) => crate::keys::run(&authed_client(&api_url, store).await?, action).await,
        },
        Command::Usage { days, action } => match action {
            None => cmd_usage(&api_url, days, store).await,
            Some(action) => crate::usage::run(&authed_client(&api_url, store).await?, action).await,
        },
        Command::Models => cmd_models(&api_url, store).await,
        Command::Knowledge { action } => {
            crate::knowledge::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Integrations { action } => {
            crate::integrations::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Fleet { action } => match action {
            FleetCommand::Status { backend_id } => {
                cmd_fleet_status(&api_url, backend_id, store).await
            }
            FleetCommand::Backends { action } => {
                crate::fleet::run_backends(&authed_client(&api_url, store).await?, action).await
            }
            FleetCommand::Savings { since, kind } => {
                let out = crate::fleet::execute_savings(
                    &authed_client(&api_url, store).await?,
                    since,
                    kind,
                )
                .await?;
                println!("{out}");
                Ok(())
            }
            FleetCommand::Chargeback {
                since,
                team_id,
                deployment_id,
                kind,
            } => {
                let out = crate::fleet::execute_chargeback(
                    &authed_client(&api_url, store).await?,
                    since,
                    team_id,
                    deployment_id,
                    kind,
                )
                .await?;
                println!("{out}");
                Ok(())
            }
            FleetCommand::PriceSuggestion {
                comparison_model,
                kind,
            } => {
                let out = crate::fleet::execute_price_suggestion(
                    &authed_client(&api_url, store).await?,
                    comparison_model,
                    kind,
                )
                .await?;
                println!("{out}");
                Ok(())
            }
            FleetCommand::Models { action } => {
                let out =
                    crate::fleet::execute_models(&authed_client(&api_url, store).await?, action)
                        .await?;
                println!("{out}");
                Ok(())
            }
            FleetCommand::Vllm { action } => {
                crate::vllm::run(&authed_client(&api_url, store).await?, action).await
            }
            FleetCommand::Llamacpp { action } => {
                crate::llamacpp::run(&authed_client(&api_url, store).await?, action).await
            }
            FleetCommand::Secrets { action } => {
                crate::secrets::run(&authed_client(&api_url, store).await?, action).await
            }
        },
        Command::Providers { action } => {
            crate::providers::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Users { action } => {
            crate::users::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Orgs { action } => {
            crate::orgs::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Teams { action } => {
            crate::teams::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Quotas { action } => {
            crate::quotas::run_quotas(&authed_client(&api_url, store).await?, action).await
        }
        Command::PooledQuota { action } => {
            crate::quotas::run_pooled(&authed_client(&api_url, store).await?, action).await
        }
        Command::Routing { action } => {
            crate::routing::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::SecurityPolicies { action } => {
            crate::security_policies::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Hooks { action } => {
            crate::hooks::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Memory { action } => {
            crate::memory::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::CacheConfigs { action } => {
            crate::cache_configs::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Ollama { action } => {
            crate::ollama::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Cilium { action } => {
            crate::cilium::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::System { action } => {
            crate::system::run(&authed_client(&api_url, store).await?, action).await
        }
        Command::Harness {
            action: HarnessCommand::Sync { output },
        } => cmd_harness_sync(&api_url, output.as_deref()),
        Command::Apply { file, confirm } => {
            cmd_apply(&api_url, &file, confirm.as_deref(), store).await
        }
        Command::Openshell { action } => match action {
            crate::openshell::OpenShellCommand::Sandbox(args) => {
                crate::openshell::run_sandbox(*args).await
            }
            other => {
                let token = resolve_token(&api_url, store).await?;
                let client = ApiClient::new(&api_url, Some(token))?;
                crate::openshell::run(&client, other).await
            }
        },
        Command::Sandbox(args) => crate::openshell::run_sandbox(*args).await,
    }
}

async fn cmd_auth(api_url: &str, action: AuthCommand, store: &dyn TokenStore) -> Result<()> {
    let client = authed_client(api_url, store).await?;
    match action {
        AuthCommand::Me => print_json(&client.auth_me().await?),
        AuthCommand::Verify => print_json(&client.auth_verify().await?),
        AuthCommand::ChangePassword {
            current_password,
            new_password,
        } => {
            let current = match current_password {
                Some(p) => p,
                None => rpassword::prompt_password("Current password: ")?,
            };
            let new = match new_password {
                Some(p) => p,
                None => rpassword::prompt_password("New password: ")?,
            };
            print_json(&client.change_password(&current, &new).await?)
        }
    }
}

async fn cmd_mcp(api_url: &str, store: &dyn TokenStore) -> Result<()> {
    let token = resolve_token(api_url, store).await?;
    crate::mcp_shim::run(api_url, &token).await
}

async fn cmd_login(
    api_url: &str,
    basic: bool,
    username: Option<String>,
    store: &dyn TokenStore,
    opener: &dyn BrowserOpener,
) -> Result<()> {
    if basic {
        let username = match username {
            Some(u) => u,
            None => prompt_line("Username: ")?,
        };
        let password = rpassword::prompt_password("Password: ")?;
        crate::auth::login_basic(api_url, &username, &password, store).await
    } else {
        crate::auth::login_oauth(api_url, store, opener).await
    }
}

fn prompt_line(prompt: &str) -> Result<String> {
    use std::io::Write as _;
    print!("{prompt}");
    std::io::stdout().flush()?;
    let mut line = String::new();
    std::io::stdin().read_line(&mut line)?;
    Ok(line.trim().to_string())
}

/// Starts the per-user link flow for a registered external MCP endpoint.
///
/// `started.auth_url` is server-supplied and must never be opened
/// unvalidated -- see `crate::browser`. The endpoint's own admin-registered
/// `url` (fetched separately, *before* the link call) is the trusted host
/// the returned `auth_url` is checked against, since a `link` flow
/// legitimately redirects to a third-party IdP host (the external MCP
/// endpoint's own OAuth server) rather than this deployment's own host.
async fn cmd_link(
    api_url: &str,
    endpoint_id: &str,
    store: &dyn TokenStore,
    opener: &dyn BrowserOpener,
) -> Result<()> {
    let token = resolve_token(api_url, store).await?;
    let client = ApiClient::new(api_url, Some(token))?;
    let endpoint = client.get_mcp_endpoint(endpoint_id).await?;
    let expected_host = crate::browser::host_of(&endpoint.url)?;

    let started = client.start_link(endpoint_id).await?;
    println!("Opening your browser to link this account to endpoint '{endpoint_id}':");
    println!("{}", started.auth_url);

    crate::browser::validate_redirect_url(&started.auth_url, &expected_host)
        .and_then(|_| opener.open(&started.auth_url))
}

async fn cmd_keys(api_url: &str, store: &dyn TokenStore) -> Result<()> {
    let token = resolve_token(api_url, store).await?;
    let client = ApiClient::new(api_url, Some(token))?;
    let keys = client.list_keys().await?;
    print_json(&keys.keys)
}

async fn cmd_usage(api_url: &str, days: u32, store: &dyn TokenStore) -> Result<()> {
    let token = resolve_token(api_url, store).await?;
    let client = ApiClient::new(api_url, Some(token))?;
    let usage = client.usage_summary(days).await?;
    print_json(&usage)
}

async fn cmd_models(api_url: &str, store: &dyn TokenStore) -> Result<()> {
    let token = resolve_token(api_url, store).await?;
    let client = ApiClient::new(api_url, Some(token))?;
    let models = client.list_models().await?;
    print_json(&models.data)
}

async fn cmd_fleet_status(
    api_url: &str,
    backend_id: Option<i64>,
    store: &dyn TokenStore,
) -> Result<()> {
    let client = authed_client(api_url, store).await?;
    let status = match backend_id {
        Some(id) => client.fleet_backend_health(id).await?,
        None => client.fleet_status().await?,
    };
    print_json(&status)
}

fn cmd_harness_sync(api_url: &str, output: Option<&std::path::Path>) -> Result<()> {
    match output {
        Some(path) => {
            crate::harness_sync::write_mcp_config(api_url, path)?;
            println!(
                "Wrote default-disabled MCP configuration to {}",
                path.display()
            );
            Ok(())
        }
        None => print_json(&crate::harness_sync::render_mcp_config(api_url)?),
    }
}

async fn cmd_apply(
    api_url: &str,
    file: &std::path::Path,
    confirm: Option<&str>,
    store: &dyn TokenStore,
) -> Result<()> {
    let manifest = tokio::fs::read_to_string(file).await.map_err(|err| {
        CliError::InvalidInput(format!("cannot read manifest {}: {err}", file.display()))
    })?;
    let token = resolve_token(api_url, store).await?;
    let client = ApiClient::new(api_url, Some(token))?;
    let result = client
        .apply_manifest(&manifest, confirm.is_none(), confirm)
        .await?;
    print_json(&result)
}

/// Renders a keys/usage/models command's raw JSON with any obvious token
/// fields masked -- used by callers that print user-supplied objects where
/// a server might (incorrectly) echo a secret back. Currently unused by
/// the direct pass-through commands above (server responses for these
/// endpoints don't carry secrets), kept for defense-in-depth if a future
/// endpoint's response shape changes; covered by its own unit test so it
/// doesn't silently rot.
#[allow(dead_code)]
pub fn mask_secrets_in_value(value: &mut serde_json::Value) {
    const SECRET_KEYS: [&str; 5] = [
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "secret",
    ];
    match value {
        serde_json::Value::Object(map) => {
            for (key, v) in map.iter_mut() {
                if SECRET_KEYS.contains(&key.as_str()) {
                    if let serde_json::Value::String(s) = v {
                        *s = mask_token(s);
                    }
                } else {
                    mask_secrets_in_value(v);
                }
            }
        }
        serde_json::Value::Array(items) => {
            for item in items {
                mask_secrets_in_value(item);
            }
        }
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::browser::test_support::RecordingBrowserOpener;
    use crate::token_store::test_support::InMemoryTokenStore;
    use crate::token_store::StoredTokens;
    use wiremock::matchers::{method, path};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    fn logged_in_store(api_url: &str) -> InMemoryTokenStore {
        let store = InMemoryTokenStore::default();
        store
            .save(&StoredTokens {
                access_token: "at-test".into(),
                refresh_token: Some("rt-test".into()),
                expires_at: chrono_now_plus(3600),
                api_url: api_url.to_string(),
            })
            .expect("seed store");
        store
    }

    fn chrono_now_plus(secs: i64) -> i64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs() as i64)
            .unwrap_or(0)
            + secs
    }

    fn cli_for(api_url: &str, command: Command) -> Cli {
        Cli {
            api_url: Some(api_url.to_string()),
            command,
        }
    }

    #[tokio::test]
    async fn run_keys_prints_key_list() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/keys"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "keys": [{"id": "key-1"}]
            })))
            .mount(&server)
            .await;

        let store = logged_in_store(&server.uri());
        run(
            cli_for(&server.uri(), Command::Keys { action: None }),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect("run keys");
    }

    #[tokio::test]
    async fn run_usage_prints_summary() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/usage/summary"))
            .respond_with(
                ResponseTemplate::new(200).set_body_json(serde_json::json!({"total_tokens": 1})),
            )
            .mount(&server)
            .await;

        let store = logged_in_store(&server.uri());
        run(
            cli_for(
                &server.uri(),
                Command::Usage {
                    days: 14,
                    action: None,
                },
            ),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect("run usage");
    }

    #[tokio::test]
    async fn run_models_prints_model_list() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/v1/models"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"data": []})))
            .mount(&server)
            .await;

        let store = logged_in_store(&server.uri());
        run(
            cli_for(&server.uri(), Command::Models),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect("run models");
    }

    #[tokio::test]
    async fn run_fleet_status_prints_status() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/fleet/backends"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_json(serde_json::json!({"status": "success", "data": []})),
            )
            .mount(&server)
            .await;

        let store = logged_in_store(&server.uri());
        let cmd = Command::Fleet {
            action: FleetCommand::Status { backend_id: None },
        };
        run(
            cli_for(&server.uri(), cmd),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect("run fleet status");
    }

    #[tokio::test]
    async fn run_fleet_vllm_and_secrets_dispatch_to_their_endpoints() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/fleet/vllm/deployments"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_json(serde_json::json!({"status": "success", "data": []})),
            )
            .expect(1)
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/api/v1/fleet/secrets"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_json(serde_json::json!({"status": "success", "data": []})),
            )
            .expect(1)
            .mount(&server)
            .await;

        let store = logged_in_store(&server.uri());
        let vllm = Command::Fleet {
            action: FleetCommand::Vllm {
                action: crate::vllm::VllmCommand::List {
                    status: None,
                    json: false,
                },
            },
        };
        run(
            cli_for(&server.uri(), vllm),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect("run fleet vllm list");
        let secrets = Command::Fleet {
            action: FleetCommand::Secrets {
                action: crate::secrets::SecretsCommand::List { json: false },
            },
        };
        run(
            cli_for(&server.uri(), secrets),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect("run fleet secrets list");
    }

    #[tokio::test]
    async fn run_fleet_llamacpp_dispatches_to_its_endpoint() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/llamacpp/deployments"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_json(serde_json::json!({"deployments": [], "pagination": {}})),
            )
            .expect(1)
            .mount(&server)
            .await;
        let store = logged_in_store(&server.uri());
        let cmd = Command::Fleet {
            action: FleetCommand::Llamacpp {
                action: crate::llamacpp::LlamaCppCommand::List {
                    topology: None,
                    json: false,
                },
            },
        };
        run(
            cli_for(&server.uri(), cmd),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect("run fleet llamacpp list");
    }

    #[tokio::test]
    async fn run_link_opens_browser_only_after_host_matches_registered_endpoint() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/integrations/mcp-endpoints/elder-1"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "id": "elder-1",
                "url": "https://elder.example"
            })))
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/api/v1/integrations/mcp-endpoints/elder-1/link"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "auth_url": "https://elder.example/authorize"
            })))
            .mount(&server)
            .await;

        let store = logged_in_store(&server.uri());
        let cmd = Command::Link {
            endpoint_id: "elder-1".to_string(),
        };
        let opener = RecordingBrowserOpener::default();
        run(cli_for(&server.uri(), cmd), &store, &opener)
            .await
            .expect("run link");

        // Never a real browser launch -- only ever the recording fake.
        assert_eq!(
            opener.opened_urls(),
            vec!["https://elder.example/authorize".to_string()]
        );
    }

    #[tokio::test]
    async fn run_link_refuses_to_open_when_auth_url_is_off_host() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/integrations/mcp-endpoints/elder-1"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "id": "elder-1",
                "url": "https://elder.example"
            })))
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/api/v1/integrations/mcp-endpoints/elder-1/link"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                // A compromised/MITM'd server returning a phishing host
                // instead of the registered elder.example endpoint.
                "auth_url": "https://attacker.example/phish"
            })))
            .mount(&server)
            .await;

        let store = logged_in_store(&server.uri());
        let cmd = Command::Link {
            endpoint_id: "elder-1".to_string(),
        };
        let opener = RecordingBrowserOpener::default();
        let err = run(cli_for(&server.uri(), cmd), &store, &opener)
            .await
            .expect_err("should refuse off-host redirect");

        assert!(matches!(err, CliError::OAuth(_)));
        assert!(
            opener.opened_urls().is_empty(),
            "must never reach the opener on rejection"
        );
    }

    #[tokio::test]
    async fn run_link_refuses_to_open_non_https_auth_url() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/integrations/mcp-endpoints/elder-1"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "id": "elder-1",
                "url": "https://elder.example"
            })))
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/api/v1/integrations/mcp-endpoints/elder-1/link"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "auth_url": "javascript:alert(document.cookie)"
            })))
            .mount(&server)
            .await;

        let store = logged_in_store(&server.uri());
        let cmd = Command::Link {
            endpoint_id: "elder-1".to_string(),
        };
        let opener = RecordingBrowserOpener::default();
        let err = run(cli_for(&server.uri(), cmd), &store, &opener)
            .await
            .expect_err("should refuse javascript: scheme");

        assert!(matches!(err, CliError::OAuth(_)));
        assert!(
            opener.opened_urls().is_empty(),
            "must never reach the opener on rejection"
        );
    }

    #[tokio::test]
    async fn run_knowledge_upload_missing_file_errors_without_a_network_call() {
        let store = logged_in_store("https://host.example");
        let cmd = Command::Knowledge {
            action: crate::knowledge::KnowledgeCommand::Upload {
                path: PathBuf::from("/no/such/file.md"),
            },
        };
        let err = run(
            cli_for("https://host.example", cmd),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect_err("should fail");
        assert!(matches!(err, CliError::InvalidInput(_)));
    }

    #[tokio::test]
    async fn run_knowledge_upload_success() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/api/v1/knowledge"))
            .respond_with(
                ResponseTemplate::new(200).set_body_json(serde_json::json!({"status": "queued"})),
            )
            .mount(&server)
            .await;

        let file_path =
            std::env::temp_dir().join(format!("waddleai-cli-upload-{}.md", uuid::Uuid::new_v4()));
        std::fs::write(&file_path, b"# doc\n").expect("write scratch file");

        let store = logged_in_store(&server.uri());
        let cmd = Command::Knowledge {
            action: crate::knowledge::KnowledgeCommand::Upload {
                path: file_path.clone(),
            },
        };
        run(
            cli_for(&server.uri(), cmd),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect("run knowledge upload");

        let _ = std::fs::remove_file(&file_path);
    }

    #[tokio::test]
    async fn run_logout_clears_store() {
        let store = logged_in_store("https://host.example");
        run(
            cli_for("https://host.example", Command::Logout),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect("run logout");
        assert!(store.load().expect("load").is_none());
    }

    // `Command::Mcp`'s dispatch (`cmd_mcp`) is deliberately not exercised via
    // an in-process `run()` call here: `mcp_shim::run` reads real process
    // stdin with no injectable seam, and this test binary's stdin is
    // ambient (whatever invoked `cargo test`) -- asserting on it here would
    // either be meaningless (already-closed stdin) or, worse, hang the
    // suite under an interactive terminal. `tests/cli_integration.rs`
    // covers this end-to-end against the compiled binary with
    // `Stdio::piped()`, which controls stdin explicitly and is the correct
    // place for this assertion; `forward_one_message`/`forward_sse_body` in
    // `mcp_shim.rs` cover the forwarding logic itself in-process.

    #[tokio::test]
    async fn run_returns_not_logged_in_when_store_empty_and_no_env_key() {
        std::env::remove_var("WADDLEAI_API_KEY");
        let store = InMemoryTokenStore::default();
        let err = run(
            cli_for("https://host.example", Command::Keys { action: None }),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect_err("should fail");
        assert!(matches!(err, CliError::NotLoggedIn));
    }

    #[tokio::test]
    async fn run_auth_me_verify_and_change_password() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/auth/me"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"id": 1})))
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/api/v1/auth/verify"))
            .respond_with(
                ResponseTemplate::new(200).set_body_json(serde_json::json!({"user": {"id": 1}})),
            )
            .mount(&server)
            .await;
        Mock::given(method("POST"))
            .and(path("/api/v1/auth/change-password"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_json(serde_json::json!({"message": "Password changed"})),
            )
            .mount(&server)
            .await;

        let store = logged_in_store(&server.uri());
        let opener = RecordingBrowserOpener::default();
        run(
            cli_for(
                &server.uri(),
                Command::Auth {
                    action: AuthCommand::Me,
                },
            ),
            &store,
            &opener,
        )
        .await
        .expect("auth me");
        run(
            cli_for(
                &server.uri(),
                Command::Auth {
                    action: AuthCommand::Verify,
                },
            ),
            &store,
            &opener,
        )
        .await
        .expect("auth verify");
        run(
            cli_for(
                &server.uri(),
                Command::Auth {
                    action: AuthCommand::ChangePassword {
                        current_password: Some("old-pass-1".into()),
                        new_password: Some("new-pass-2".into()),
                    },
                },
            ),
            &store,
            &opener,
        )
        .await
        .expect("auth change-password");
    }

    #[test]
    fn mask_secrets_in_value_redacts_known_keys_recursively() {
        let mut value = serde_json::json!({
            "id": "key-1",
            "api_key": "wa-abcdefghijklmnop",
            "nested": { "access_token": "wa-zzzzzzzzzzzzzzzz" },
            "list": [{ "refresh_token": "rt-abcdefghijklmnop" }]
        });
        mask_secrets_in_value(&mut value);
        assert_eq!(value["id"], "key-1");
        assert_eq!(value["api_key"], mask_token("wa-abcdefghijklmnop"));
        assert_eq!(
            value["nested"]["access_token"],
            mask_token("wa-zzzzzzzzzzzzzzzz")
        );
        assert_eq!(
            value["list"][0]["refresh_token"],
            mask_token("rt-abcdefghijklmnop")
        );
    }

    fn unique_tmp(name: &str) -> std::path::PathBuf {
        std::env::temp_dir().join(format!("waddleai-cli-test-{}-{name}", std::process::id()))
    }

    #[tokio::test]
    async fn run_apply_dry_run_when_no_confirm_plan_id() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/api/v1/manifests/apply"))
            .and(wiremock::matchers::body_partial_json(
                serde_json::json!({"manifest": "kind: Team", "dry_run": true}),
            ))
            .respond_with(
                ResponseTemplate::new(200).set_body_json(serde_json::json!({"plan_id": "p1"})),
            )
            .expect(1)
            .mount(&server)
            .await;
        let manifest = unique_tmp("apply-dry.yaml");
        std::fs::write(&manifest, "kind: Team").expect("write manifest");
        let store = logged_in_store(&server.uri());
        let cmd = Command::Apply {
            file: manifest.clone(),
            confirm: None,
        };
        let res = run(
            cli_for(&server.uri(), cmd),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await;
        let _ = std::fs::remove_file(&manifest);
        res.expect("dry-run apply");
    }

    #[tokio::test]
    async fn run_apply_with_confirm_sends_plan_id_and_not_dry_run() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/api/v1/manifests/apply"))
            .and(wiremock::matchers::body_partial_json(
                serde_json::json!({"dry_run": false, "plan_id": "p1"}),
            ))
            .respond_with(
                ResponseTemplate::new(200).set_body_json(serde_json::json!({"applied": true})),
            )
            .expect(1)
            .mount(&server)
            .await;
        let manifest = unique_tmp("apply-confirm.yaml");
        std::fs::write(&manifest, "kind: Team").expect("write manifest");
        let store = logged_in_store(&server.uri());
        let cmd = Command::Apply {
            file: manifest.clone(),
            confirm: Some("p1".into()),
        };
        let res = run(
            cli_for(&server.uri(), cmd),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await;
        let _ = std::fs::remove_file(&manifest);
        res.expect("confirmed apply");
    }

    #[tokio::test]
    async fn run_apply_unreadable_manifest_errors_before_any_network_call() {
        let store = InMemoryTokenStore::default();
        let cmd = Command::Apply {
            file: unique_tmp("does-not-exist.yaml"),
            confirm: None,
        };
        let err = run(
            cli_for("http://127.0.0.1:1", cmd),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await
        .expect_err("missing manifest");
        assert!(matches!(err, CliError::InvalidInput(_)), "got {err:?}");
    }

    #[tokio::test]
    async fn run_apply_server_error_propagates() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/api/v1/manifests/apply"))
            .respond_with(ResponseTemplate::new(500))
            .mount(&server)
            .await;
        let manifest = unique_tmp("apply-500.yaml");
        std::fs::write(&manifest, "kind: Team").expect("write manifest");
        let store = logged_in_store(&server.uri());
        let cmd = Command::Apply {
            file: manifest.clone(),
            confirm: None,
        };
        let res = run(
            cli_for(&server.uri(), cmd),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await;
        let _ = std::fs::remove_file(&manifest);
        assert!(res.is_err());
    }

    #[tokio::test]
    async fn run_harness_sync_stdout_and_file_output() {
        let store = InMemoryTokenStore::default();
        let opener = RecordingBrowserOpener::default();
        let to_stdout = Command::Harness {
            action: HarnessCommand::Sync { output: None },
        };
        run(
            cli_for("https://waddleai.example", to_stdout),
            &store,
            &opener,
        )
        .await
        .expect("sync to stdout");

        let out = unique_tmp("harness.json");
        let to_file = Command::Harness {
            action: HarnessCommand::Sync {
                output: Some(out.clone()),
            },
        };
        run(
            cli_for("https://waddleai.example", to_file),
            &store,
            &opener,
        )
        .await
        .expect("sync to file");
        let written = std::fs::read_to_string(&out).expect("file written");
        let _ = std::fs::remove_file(&out);
        assert!(written.contains("waddleai.example"), "{written}");
    }

    #[tokio::test]
    async fn run_harness_sync_unwritable_output_errors() {
        let store = InMemoryTokenStore::default();
        let cmd = Command::Harness {
            action: HarnessCommand::Sync {
                output: Some(unique_tmp("no-such-dir").join("nested/out.json")),
            },
        };
        let res = run(
            cli_for("https://waddleai.example", cmd),
            &store,
            &RecordingBrowserOpener::default(),
        )
        .await;
        assert!(res.is_err());
    }

    #[tokio::test]
    async fn run_sandbox_alias_and_openshell_sandbox_dry_run_without_login() {
        let store = InMemoryTokenStore::default();
        let opener = RecordingBrowserOpener::default();
        let make_args = || crate::openshell::OpenShellSandboxArgs {
            claude: true,
            codex: false,
            agy: false,
            opencode: false,
            agent: None,
            image: None,
            policy: None,
            workdir: Some(std::env::temp_dir()),
            gateway: None,
            keep: false,
            dry_run: true,
            openshell_bin: PathBuf::from("openshell"),
            args: vec![],
        };

        run(
            cli_for(
                "https://waddleai.example",
                Command::Sandbox(Box::new(make_args())),
            ),
            &store,
            &opener,
        )
        .await
        .expect("top-level sandbox dry-run");

        run(
            cli_for(
                "https://waddleai.example",
                Command::Openshell {
                    action: crate::openshell::OpenShellCommand::Sandbox(Box::new(make_args())),
                },
            ),
            &store,
            &opener,
        )
        .await
        .expect("openshell sandbox dry-run");
    }
}
