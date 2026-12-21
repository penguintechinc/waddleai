//! `waddleai openshell` subcommand — thin client over `/api/v1/openshell/*`
//! plus local sandbox launcher (`waddleai openshell sandbox` / `waddleai sandbox`).
//!
//! Supports reading the active config (JSON, `gateway.toml`, or `agent-policy.yaml`),
//! updating any toggle or field via flags or JSON/file patch, resetting to PenguinTech
//! base defaults, fetching the `penguind` client bootstrap profile, linting policy
//! YAML, listing Foundation bundles, and building/executing redacted OpenShell
//! sandbox launches without passing secrets on argv or in logs.

use std::fmt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::str::FromStr;

use clap::{Args, Subcommand};
use serde::Serialize;
use serde_json::{json, Map, Value};

use crate::api_client::ApiClient;
use crate::error::{CliError, Result};

const MAX_BIND_MOUNTS: usize = 3;
const LOGIN_KEYRING_SEED: &str =
    "[keyring]\ndisplay-name=login\nctime=0\nmtime=0\nlock-on-idle=false\nlock-after=false\n";

#[derive(Debug, Subcommand)]
pub enum OpenShellCommand {
    /// Show the organization's OpenShell server and policy configuration.
    Get {
        /// Print only the rendered gateway.toml (Schema v2).
        #[arg(long, conflicts_with = "policy_yaml")]
        gateway_toml: bool,
        /// Print only the rendered agent-policy.yaml (v1).
        #[arg(long)]
        policy_yaml: bool,
    },
    /// Update any OpenShell toggle or field (supports flags, --json, or --file).
    Set(Box<OpenShellSetArgs>),
    /// Reset OpenShell configuration to PenguinTech base defaults.
    Reset,
    /// Fetch the client bootstrap profile consumed by penguind.
    Profile,
    /// Lint an OpenShell policy YAML document via /api/v1/openshell/policy/lint.
    Lint {
        /// Optional path to a policy YAML file to lint (defaults to active server policy).
        #[arg(long)]
        file: Option<PathBuf>,
    },
    /// List available OpenShell Foundation bundles via /api/v1/openshell/bundles.
    Bundles,
    /// Launch a coding agent inside an OpenShell sandbox.
    Sandbox(Box<OpenShellSandboxArgs>),
}

#[derive(Debug, Args)]
pub struct OpenShellSetArgs {
    /// Raw JSON patch object (can set any nested field in compute/network/credentials/filesystem/display).
    #[arg(long)]
    pub json: Option<String>,
    /// Path to a JSON patch file.
    #[arg(long)]
    pub file: Option<PathBuf>,
    /// Toggle OpenShell enabled state.
    #[arg(long)]
    pub enabled: Option<bool>,
    /// Override gateway URL.
    #[arg(long)]
    pub gateway_url: Option<String>,
    /// Set gateway compute driver (vm|kata-clh|docker|podman).
    #[arg(long)]
    pub compute_driver: Option<String>,
    /// Toggle allow_unauthenticated_users (local dev only).
    #[arg(long)]
    pub allow_unauthenticated: Option<bool>,
    /// Set VM vCPU count.
    #[arg(long)]
    pub vcpus: Option<u32>,
    /// Set VM memory in MiB.
    #[arg(long)]
    pub memory_mib: Option<u32>,
    /// Set VM overlay disk in GiB.
    #[arg(long)]
    pub overlay_disk_gib: Option<u32>,
    /// Set default egress policy (deny|allow).
    #[arg(long)]
    pub default_egress: Option<String>,
    /// Toggle workspace_rw filesystem mount.
    #[arg(long)]
    pub workspace_rw: Option<bool>,
    /// Toggle host display forwarding into the sandbox (Ubuntu 26.04 LTS defaults).
    #[arg(long)]
    pub display_enabled: Option<bool>,
    /// Set display backend (wayland|x11|headless).
    #[arg(long)]
    pub display_backend: Option<String>,
    /// Set WAYLAND_DISPLAY socket name (e.g. wayland-0).
    #[arg(long)]
    pub wayland_display: Option<String>,
    /// Set X11/XWayland DISPLAY value (e.g. :0).
    #[arg(long)]
    pub x11_display: Option<String>,
    /// Set XDG_RUNTIME_DIR path (e.g. /run/user/1000).
    #[arg(long)]
    pub xdg_runtime_dir: Option<String>,
    /// Toggle unsetting D-Bus keyring when headless.
    #[arg(long)]
    pub disable_dbus_keyring: Option<bool>,
}

/// CLI arguments for `waddleai openshell sandbox` and `waddleai sandbox`.
#[derive(Debug, Clone, Args)]
pub struct OpenShellSandboxArgs {
    /// Launch Claude Code inside the sandbox.
    #[arg(long)]
    pub claude: bool,
    /// Launch OpenAI Codex CLI inside the sandbox.
    #[arg(long)]
    pub codex: bool,
    /// Launch Antigravity CLI (agy) inside the sandbox.
    #[arg(long)]
    pub agy: bool,
    /// Launch OpenCode inside the sandbox.
    #[arg(long)]
    pub opencode: bool,
    /// Select agent by name (claude|codex|agy|antigravity|opencode).
    #[arg(long)]
    pub agent: Option<String>,
    /// Override sandbox rootfs image tarball path.
    #[arg(long)]
    pub image: Option<PathBuf>,
    /// Override agent-policy.yaml path.
    #[arg(long)]
    pub policy: Option<PathBuf>,
    /// Workspace directory to mount at /workspace/project (defaults to current directory).
    #[arg(long)]
    pub workdir: Option<PathBuf>,
    /// Override OpenShell gateway endpoint.
    #[arg(long)]
    pub gateway: Option<String>,
    /// Keep the sandbox running after the agent exits (default passes --no-keep).
    #[arg(long)]
    pub keep: bool,
    /// Print the redacted launch plan JSON without spawning openshell.
    #[arg(long)]
    pub dry_run: bool,
    /// Override the openshell CLI binary path.
    #[arg(long, default_value = "openshell")]
    pub openshell_bin: PathBuf,
    /// Trailing arguments passed through to the agent inside the sandbox.
    #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
    pub args: Vec<String>,
}

/// Coding agent executable supported inside an OpenShell sandbox.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AgentKind {
    Claude,
    Codex,
    Agy,
    OpenCode,
}

impl AgentKind {
    pub fn binary_name(self) -> &'static str {
        match self {
            AgentKind::Claude => "claude",
            AgentKind::Codex => "codex",
            AgentKind::Agy => "agy",
            AgentKind::OpenCode => "opencode",
        }
    }

    pub fn dotdir_rel(self) -> &'static str {
        match self {
            AgentKind::Claude => ".claude",
            AgentKind::Codex => ".codex",
            AgentKind::Agy => ".gemini",
            AgentKind::OpenCode => ".config/opencode",
        }
    }
}

impl fmt::Display for AgentKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.binary_name())
    }
}

impl FromStr for AgentKind {
    type Err = CliError;

    fn from_str(s: &str) -> Result<Self> {
        match s.trim().to_ascii_lowercase().as_str() {
            "claude" => Ok(AgentKind::Claude),
            "codex" => Ok(AgentKind::Codex),
            "agy" | "antigravity" => Ok(AgentKind::Agy),
            "opencode" => Ok(AgentKind::OpenCode),
            other => Err(CliError::InvalidInput(format!(
                "unknown agent '{other}' (expected claude, codex, agy, antigravity, or opencode)"
            ))),
        }
    }
}

/// Host git common dir and in-VM `GIT_DIR` mapping for a linked git worktree.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorktreeMount {
    pub host_git_common: PathBuf,
    pub vm_git_dir: String,
}

/// Bind mount serialized into OpenShell's `--driver-config-json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct BindMount {
    #[serde(rename = "type")]
    pub mount_type: String,
    pub source: String,
    pub target: String,
    pub read_only: bool,
}

/// Prepared sandbox launch plan keeping secret env vars separate from argv.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SandboxLaunchPlan {
    pub program: PathBuf,
    pub args: Vec<String>,
    pub secret_env: Vec<(String, String)>,
    pub mounts: Vec<BindMount>,
    pub resolved_image: Option<PathBuf>,
    pub policy_path: PathBuf,
}

impl SandboxLaunchPlan {
    /// Return a JSON summary safe for stdout/logs with secret values stripped.
    pub fn redacted_summary(&self) -> Value {
        let secret_env_keys: Vec<&str> = self.secret_env.iter().map(|(k, _)| k.as_str()).collect();
        json!({
            "program": self.program.display().to_string(),
            "args": self.args,
            "secret_env_keys": secret_env_keys,
            "mounts": self.mounts,
            "resolved_image": self.resolved_image.as_ref().map(|p| p.display().to_string()),
            "policy_path": self.policy_path.display().to_string(),
        })
    }
}

pub async fn run(client: &ApiClient, action: OpenShellCommand) -> Result<()> {
    match action {
        OpenShellCommand::Get {
            gateway_toml,
            policy_yaml,
        } => {
            let body: Value = client.get_json("/api/v1/openshell/config").await?;
            if gateway_toml {
                println!("{}", body["gateway_toml"].as_str().unwrap_or_default());
            } else if policy_yaml {
                println!("{}", body["agent_policy_yaml"].as_str().unwrap_or_default());
            } else {
                println!("{}", serde_json::to_string_pretty(&body)?);
            }
            Ok(())
        }
        OpenShellCommand::Set(args) => {
            let body = build_set_patch(*args)?;
            let updated: Value = client.put_json("/api/v1/openshell/config", &body).await?;
            println!("{}", serde_json::to_string_pretty(&updated)?);
            Ok(())
        }
        OpenShellCommand::Reset => {
            let body: Value = client
                .post_json_empty("/api/v1/openshell/config/reset")
                .await?;
            println!("{}", serde_json::to_string_pretty(&body)?);
            Ok(())
        }
        OpenShellCommand::Profile => {
            let body: Value = client.get_json("/api/v1/openshell/client-profile").await?;
            println!("{}", serde_json::to_string_pretty(&body)?);
            Ok(())
        }
        OpenShellCommand::Lint { file } => {
            let body: Value = match file {
                Some(path) => {
                    let yaml = std::fs::read_to_string(&path)?;
                    client
                        .post_json(
                            "/api/v1/openshell/policy/lint",
                            &json!({ "policy_yaml": yaml }),
                        )
                        .await?
                }
                None => {
                    client
                        .post_json_empty("/api/v1/openshell/policy/lint")
                        .await?
                }
            };
            println!("{}", serde_json::to_string_pretty(&body)?);
            Ok(())
        }
        OpenShellCommand::Bundles => {
            let body: Value = client.get_json("/api/v1/openshell/bundles").await?;
            println!("{}", serde_json::to_string_pretty(&body)?);
            Ok(())
        }
        OpenShellCommand::Sandbox(args) => run_sandbox(*args).await,
    }
}

fn build_set_patch(args: OpenShellSetArgs) -> Result<Value> {
    let OpenShellSetArgs {
        json,
        file,
        enabled,
        gateway_url,
        compute_driver,
        allow_unauthenticated,
        vcpus,
        memory_mib,
        overlay_disk_gib,
        default_egress,
        workspace_rw,
        display_enabled,
        display_backend,
        wayland_display,
        x11_display,
        xdg_runtime_dir,
        disable_dbus_keyring,
    } = args;

    let mut root: Map<String, Value> = if let Some(path) = file {
        let raw = std::fs::read_to_string(&path)?;
        serde_json::from_str::<Value>(&raw)?
            .as_object()
            .cloned()
            .ok_or_else(|| CliError::InvalidInput("patch file must contain a JSON object".into()))?
    } else if let Some(raw) = json {
        serde_json::from_str::<Value>(&raw)?
            .as_object()
            .cloned()
            .ok_or_else(|| CliError::InvalidInput("--json must be a JSON object".into()))?
    } else {
        Map::new()
    };

    if let Some(v) = enabled {
        root.insert("enabled".into(), Value::Bool(v));
    }
    if let Some(v) = gateway_url {
        root.insert("gateway_url".into(), Value::String(v));
    }
    if let Some(v) = compute_driver {
        root.insert("compute_driver".into(), Value::String(v));
    }
    if let Some(v) = allow_unauthenticated {
        root.insert("allow_unauthenticated_users".into(), Value::Bool(v));
    }
    if vcpus.is_some() || memory_mib.is_some() || overlay_disk_gib.is_some() {
        let compute = root
            .entry("compute")
            .or_insert_with(|| Value::Object(Map::new()))
            .as_object_mut()
            .ok_or_else(|| CliError::InvalidInput("compute must be a JSON object".into()))?;
        if let Some(v) = vcpus {
            compute.insert("vcpus".into(), Value::from(v));
        }
        if let Some(v) = memory_mib {
            compute.insert("memory_mib".into(), Value::from(v));
        }
        if let Some(v) = overlay_disk_gib {
            compute.insert("overlay_disk_gib".into(), Value::from(v));
        }
    }
    if let Some(v) = default_egress {
        let network = root
            .entry("network")
            .or_insert_with(|| Value::Object(Map::new()))
            .as_object_mut()
            .ok_or_else(|| CliError::InvalidInput("network must be a JSON object".into()))?;
        network.insert("default_egress".into(), Value::String(v));
    }
    if let Some(v) = workspace_rw {
        let fs = root
            .entry("filesystem")
            .or_insert_with(|| Value::Object(Map::new()))
            .as_object_mut()
            .ok_or_else(|| CliError::InvalidInput("filesystem must be a JSON object".into()))?;
        fs.insert("workspace_rw".into(), Value::Bool(v));
    }
    if display_enabled.is_some()
        || display_backend.is_some()
        || wayland_display.is_some()
        || x11_display.is_some()
        || xdg_runtime_dir.is_some()
        || disable_dbus_keyring.is_some()
    {
        let disp = root
            .entry("display")
            .or_insert_with(|| Value::Object(Map::new()))
            .as_object_mut()
            .ok_or_else(|| CliError::InvalidInput("display must be a JSON object".into()))?;
        if let Some(v) = display_enabled {
            disp.insert("enabled".into(), Value::Bool(v));
        }
        if let Some(v) = display_backend {
            disp.insert("backend".into(), Value::String(v));
        }
        if let Some(v) = wayland_display {
            disp.insert("wayland_display".into(), Value::String(v));
        }
        if let Some(v) = x11_display {
            disp.insert("x11_display".into(), Value::String(v));
        }
        if let Some(v) = xdg_runtime_dir {
            disp.insert("xdg_runtime_dir".into(), Value::String(v));
        }
        if let Some(v) = disable_dbus_keyring {
            disp.insert("disable_dbus_keyring_when_headless".into(), Value::Bool(v));
        }
    }

    if root.is_empty() {
        return Err(CliError::InvalidInput(
            "provide at least one flag, --json, or --file to update OpenShell config".into(),
        ));
    }
    Ok(Value::Object(root))
}

/// Resolve the single agent selected by `--claude`, `--codex`, `--agy`, `--opencode`, or `--agent`.
pub fn resolve_agent(args: &OpenShellSandboxArgs) -> Result<AgentKind> {
    let mut selected = Vec::new();
    for (enabled, kind) in [
        (args.claude, AgentKind::Claude),
        (args.codex, AgentKind::Codex),
        (args.agy, AgentKind::Agy),
        (args.opencode, AgentKind::OpenCode),
    ] {
        if enabled {
            selected.push(kind);
        }
    }
    if let Some(name) = args
        .agent
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        selected.push(AgentKind::from_str(name)?);
    }

    match selected.as_slice() {
        [only] => Ok(*only),
        [] => Err(CliError::InvalidInput(
            "select exactly one agent via --claude, --codex, --agy, --opencode, or --agent".into(),
        )),
        _ => Err(CliError::InvalidInput(
            "select only one agent flag (--claude, --codex, --agy, --opencode, or --agent)".into(),
        )),
    }
}

/// Detect whether `workdir` is a linked git worktree via its `.git` pointer file.
pub fn detect_git_worktree(workdir: &Path) -> Option<WorktreeMount> {
    let dot_git = workdir.join(".git");
    if !dot_git.is_file() {
        return None;
    }
    let contents = std::fs::read_to_string(&dot_git).ok()?;
    let raw_gitdir = contents
        .lines()
        .map(str::trim)
        .find_map(|line| line.strip_prefix("gitdir:"))?
        .trim();
    if raw_gitdir.is_empty() {
        return None;
    }

    let resolved = {
        let candidate = Path::new(raw_gitdir);
        if candidate.is_absolute() {
            candidate.to_path_buf()
        } else {
            workdir.join(candidate)
        }
    };
    let normalized = resolved.to_string_lossy().replace('\\', "/");
    let (common_str, suffix) = normalized.split_once("/worktrees/")?;
    let suffix = suffix.trim_end_matches('/');
    if common_str.is_empty() || suffix.is_empty() {
        return None;
    }
    let host_git_common = PathBuf::from(common_str);
    if !host_git_common.is_dir() {
        return None;
    }
    Some(WorktreeMount {
        host_git_common,
        vm_git_dir: format!("/workspace/.git-common/worktrees/{suffix}"),
    })
}

/// Pre-seed an unlocked VM-local GNOME keyring under `~/<dotdir>/xdg-data/keyrings/`.
pub fn ensure_vm_keyring(home_dir: &Path, agent: AgentKind) -> Result<PathBuf> {
    let dir = home_dir
        .join(agent.dotdir_rel())
        .join("xdg-data")
        .join("keyrings");
    std::fs::create_dir_all(&dir)?;

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))?;
    }

    write_file_if_absent_0600(&dir.join("default"), "login\n")?;
    write_file_if_absent_0600(&dir.join("login.keyring"), LOGIN_KEYRING_SEED)?;
    Ok(dir)
}

/// Update `~/.gemini/antigravity-cli/settings.json` only if it already exists.
pub fn ensure_agy_settings(home_dir: &Path) -> Result<bool> {
    let path = home_dir
        .join(".gemini")
        .join("antigravity-cli")
        .join("settings.json");
    if !path.is_file() {
        return Ok(false);
    }

    let raw = std::fs::read_to_string(&path)?;
    let mut doc: Value = serde_json::from_str(&raw)?;
    let obj = doc.as_object_mut().ok_or_else(|| {
        CliError::InvalidInput(format!("expected JSON object in {}", path.display()))
    })?;

    let mut changed = false;
    let workspaces = obj
        .entry("trustedWorkspaces")
        .or_insert_with(|| Value::Array(Vec::new()));
    let arr = workspaces
        .as_array_mut()
        .ok_or_else(|| CliError::InvalidInput("trustedWorkspaces must be a JSON array".into()))?;
    if !arr
        .iter()
        .any(|item| item.as_str() == Some("/workspace/project"))
    {
        arr.push(Value::String("/workspace/project".to_string()));
        changed = true;
    }

    if obj.get("colorScheme").and_then(Value::as_str) != Some("solarized dark") {
        obj.insert(
            "colorScheme".to_string(),
            Value::String("solarized dark".to_string()),
        );
        changed = true;
    }
    if obj.get("enableTerminalSandbox").and_then(Value::as_bool) != Some(false) {
        obj.insert("enableTerminalSandbox".to_string(), Value::Bool(false));
        changed = true;
    }

    if changed {
        let rendered = serde_json::to_string_pretty(&doc)? + "\n";
        write_atomic(&path, rendered.as_bytes(), 0o600)?;
    }
    Ok(changed)
}

/// Resolve the sandbox rootfs image tarball path.
pub fn resolve_rootfs_image(
    explicit: Option<&Path>,
    home_dir: &Path,
    xdg_data_home: Option<&Path>,
) -> Option<PathBuf> {
    if let Some(path) = explicit {
        return Some(path.to_path_buf());
    }
    if let Some(env_img) = std::env::var("OPENSHELL_SANDBOX_IMAGE")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
    {
        return Some(PathBuf::from(env_img));
    }
    if let Some(xdg) = xdg_data_home {
        let candidate = xdg.join("openshell").join("agent-rootfs.tar.gz");
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    let fallback = home_dir
        .join(".local")
        .join("share")
        .join("openshell")
        .join("agent-rootfs.tar.gz");
    if fallback.is_file() {
        return Some(fallback);
    }
    None
}

fn resolve_github_token_with<F>(lookup: F) -> Option<String>
where
    F: Fn(&str) -> Option<String>,
{
    for name in ["GH_TOKEN", "GITHUB_TOKEN"] {
        if let Some(val) = lookup(name)
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
        {
            return Some(val);
        }
    }
    None
}

/// Build an OpenShell launch plan enforcing `<= 3` bind mounts and `--env-from GH_TOKEN`.
pub fn build_launch_plan(
    args: &OpenShellSandboxArgs,
    workdir: &Path,
    home_dir: &Path,
    config_dir: &Path,
    xdg_data_home: Option<&Path>,
    gh_token: Option<String>,
) -> Result<SandboxLaunchPlan> {
    let agent = resolve_agent(args)?;
    let worktree = detect_git_worktree(workdir);

    let mut mounts = vec![BindMount {
        mount_type: "bind".to_string(),
        source: workdir.display().to_string(),
        target: "/workspace/project".to_string(),
        read_only: false,
    }];

    let host_dotdir = home_dir.join(agent.dotdir_rel());
    if host_dotdir.exists() {
        mounts.push(BindMount {
            mount_type: "bind".to_string(),
            source: host_dotdir.display().to_string(),
            target: format!("/sandbox/{}", agent.dotdir_rel()),
            read_only: false,
        });
    }

    if let Some(ref wt) = worktree {
        mounts.push(BindMount {
            mount_type: "bind".to_string(),
            source: wt.host_git_common.display().to_string(),
            target: "/workspace/.git-common".to_string(),
            read_only: false,
        });
    } else {
        let host_agents = home_dir.join(".agents");
        if host_agents.exists() {
            mounts.push(BindMount {
                mount_type: "bind".to_string(),
                source: host_agents.display().to_string(),
                target: "/sandbox/.agents".to_string(),
                read_only: true,
            });
        }
    }

    if mounts.len() > MAX_BIND_MOUNTS {
        return Err(CliError::InvalidInput(format!(
            "bind mount count {} exceeds maximum {}",
            mounts.len(),
            MAX_BIND_MOUNTS
        )));
    }

    let resolved_image = resolve_rootfs_image(args.image.as_deref(), home_dir, xdg_data_home);
    let policy_path = args
        .policy
        .clone()
        .unwrap_or_else(|| config_dir.join("agent-policy.yaml"));

    let mut cli_args = vec![
        "sandbox".to_string(),
        "run".to_string(),
        "--policy".to_string(),
        policy_path.display().to_string(),
    ];
    if let Some(ref img) = resolved_image {
        cli_args.push("--image".to_string());
        cli_args.push(img.display().to_string());
    }
    if let Some(endpoint) = args
        .gateway
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        cli_args.push("--gateway-endpoint".to_string());
        cli_args.push(endpoint.to_string());
    }
    if !args.keep {
        cli_args.push("--no-keep".to_string());
    }

    let driver_config = serde_json::to_string(&json!({
        "vm": {
            "mounts": &mounts,
        }
    }))?;
    cli_args.push("--driver-config-json".to_string());
    cli_args.push(driver_config);

    let sandbox_dotdir = format!("/sandbox/{}", agent.dotdir_rel());
    let mut plain_env = vec![
        ("DO_NOT_TRACK".to_string(), "1".to_string()),
        ("DISABLE_TELEMETRY".to_string(), "1".to_string()),
        ("DISABLE_ERROR_REPORTING".to_string(), "1".to_string()),
        (
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC".to_string(),
            "1".to_string(),
        ),
        ("HOME".to_string(), "/sandbox".to_string()),
        (
            "XDG_CONFIG_HOME".to_string(),
            format!("{sandbox_dotdir}/xdg-config"),
        ),
        (
            "XDG_DATA_HOME".to_string(),
            format!("{sandbox_dotdir}/xdg-data"),
        ),
        (
            "XDG_CACHE_HOME".to_string(),
            format!("{sandbox_dotdir}/xdg-cache"),
        ),
        (
            "XDG_STATE_HOME".to_string(),
            format!("{sandbox_dotdir}/xdg-state"),
        ),
        ("DBUS_SESSION_BUS_ADDRESS".to_string(), String::new()),
    ];
    if let Some(wt) = worktree {
        plain_env.push(("GIT_DIR".to_string(), wt.vm_git_dir));
        plain_env.push((
            "GIT_WORK_TREE".to_string(),
            "/workspace/project".to_string(),
        ));
    }
    for (k, v) in plain_env {
        cli_args.push("--env".to_string());
        cli_args.push(format!("{k}={v}"));
    }

    let mut secret_env = Vec::new();
    if let Some(token) = gh_token
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
    {
        secret_env.push(("GH_TOKEN".to_string(), token));
        cli_args.push("--env-from".to_string());
        cli_args.push("GH_TOKEN".to_string());
    }

    let inner_script = format!(
        "eval \"$(gnome-keyring-daemon --start --components=secrets 2>/dev/null || true)\" && cd /workspace/project && exec {} \"$@\"",
        agent.binary_name()
    );
    cli_args.push("--".to_string());
    cli_args.push("dbus-run-session".to_string());
    cli_args.push("--".to_string());
    cli_args.push("sh".to_string());
    cli_args.push("-c".to_string());
    cli_args.push(inner_script);
    cli_args.push("--".to_string());
    cli_args.extend(args.args.iter().cloned());

    Ok(SandboxLaunchPlan {
        program: args.openshell_bin.clone(),
        args: cli_args,
        secret_env,
        mounts,
        resolved_image,
        policy_path,
    })
}

/// Execute a prepared sandbox launch plan, returning the child exit code.
pub fn execute_launch_plan(plan: &SandboxLaunchPlan) -> Result<i32> {
    let status = Command::new(&plan.program)
        .args(&plan.args)
        .envs(plan.secret_env.iter().cloned())
        .stdin(Stdio::inherit())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit())
        .status()?;
    Ok(status.code().unwrap_or(1))
}

/// Run `waddleai openshell sandbox` / `waddleai sandbox`.
pub async fn run_sandbox(args: OpenShellSandboxArgs) -> Result<()> {
    let agent = resolve_agent(&args)?;
    let home_dir = dirs::home_dir()
        .ok_or_else(|| CliError::Config("cannot determine user home directory".into()))?;
    let config_dir = dirs::config_dir()
        .map(|d| d.join("openshell"))
        .unwrap_or_else(|| home_dir.join(".config").join("openshell"));
    let workdir = match args.workdir.clone() {
        Some(path) => path,
        None => std::env::current_dir()?,
    };
    let xdg_data_home = std::env::var_os("XDG_DATA_HOME").map(PathBuf::from);
    let gh_token = resolve_github_token_with(|name| std::env::var(name).ok());

    let plan = build_launch_plan(
        &args,
        &workdir,
        &home_dir,
        &config_dir,
        xdg_data_home.as_deref(),
        gh_token,
    )?;

    if args.dry_run {
        println!(
            "{}",
            serde_json::to_string_pretty(&plan.redacted_summary())?
        );
        return Ok(());
    }

    ensure_vm_keyring(&home_dir, agent)?;
    if agent == AgentKind::Agy {
        let _ = ensure_agy_settings(&home_dir)?;
    }

    let code = execute_launch_plan(&plan)?;
    if code != 0 {
        return Err(CliError::InvalidInput(format!(
            "openshell exited with status {code}"
        )));
    }
    Ok(())
}

fn write_file_if_absent_0600(path: &Path, content: &str) -> Result<()> {
    if path.exists() {
        return Ok(());
    }
    write_atomic(path, content.as_bytes(), 0o600)
}

fn write_atomic(path: &Path, bytes: &[u8], mode: u32) -> Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| CliError::InvalidInput(format!("no parent for {}", path.display())))?;
    std::fs::create_dir_all(parent)?;
    let tmp_name = format!(
        ".{}.tmp-{}",
        path.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("openshell"),
        uuid::Uuid::new_v4().simple()
    );
    let tmp_path = parent.join(tmp_name);
    std::fs::write(&tmp_path, bytes)?;

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&tmp_path, std::fs::Permissions::from_mode(mode))?;
    }
    #[cfg(not(unix))]
    {
        let _ = mode;
    }

    if let Err(err) = std::fs::rename(&tmp_path, path) {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(err.into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use wiremock::matchers::{method, path};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    fn unique_tmp_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "waddleai-cli-openshell-{label}-{}",
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn client(server: &MockServer) -> ApiClient {
        ApiClient::new(server.uri(), Some("at-test".into())).expect("client")
    }

    fn empty_sandbox_args() -> OpenShellSandboxArgs {
        OpenShellSandboxArgs {
            claude: false,
            codex: false,
            agy: false,
            opencode: false,
            agent: None,
            image: None,
            policy: None,
            workdir: None,
            gateway: None,
            keep: false,
            dry_run: false,
            openshell_bin: PathBuf::from("openshell"),
            args: vec![],
        }
    }

    #[tokio::test]
    async fn api_get_set_reset_profile_lint_and_bundles() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/openshell/config"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({
                "enabled": true,
                "gateway_toml": "[openshell]\nversion = 2\n",
                "agent_policy_yaml": "version: '1'\nname: default\n",
            })))
            .mount(&server)
            .await;
        Mock::given(method("PUT"))
            .and(path("/api/v1/openshell/config"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"enabled": true})))
            .mount(&server)
            .await;
        Mock::given(method("POST"))
            .and(path("/api/v1/openshell/config/reset"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"enabled": false})))
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/api/v1/openshell/client-profile"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"enabled": true})))
            .mount(&server)
            .await;
        Mock::given(method("POST"))
            .and(path("/api/v1/openshell/policy/lint"))
            .respond_with(
                ResponseTemplate::new(200).set_body_json(json!({"valid": true, "findings": []})),
            )
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/api/v1/openshell/bundles"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_json(json!({"bundles": ["openshell-service", "openshell-app"]})),
            )
            .mount(&server)
            .await;

        let c = client(&server);
        run(
            &c,
            OpenShellCommand::Get {
                gateway_toml: false,
                policy_yaml: false,
            },
        )
        .await
        .unwrap();
        run(
            &c,
            OpenShellCommand::Get {
                gateway_toml: true,
                policy_yaml: false,
            },
        )
        .await
        .unwrap();
        run(
            &c,
            OpenShellCommand::Get {
                gateway_toml: false,
                policy_yaml: true,
            },
        )
        .await
        .unwrap();

        run(
            &c,
            OpenShellCommand::Set(Box::new(OpenShellSetArgs {
                json: Some(r#"{"policy_name":"custom"}"#.into()),
                file: None,
                enabled: Some(true),
                gateway_url: Some("https://gw.internal:17670".into()),
                compute_driver: Some("vm".into()),
                allow_unauthenticated: Some(false),
                vcpus: Some(4),
                memory_mib: Some(8192),
                overlay_disk_gib: Some(20),
                default_egress: Some("deny".into()),
                workspace_rw: Some(true),
                display_enabled: Some(false),
                display_backend: Some("wayland".into()),
                wayland_display: Some("wayland-0".into()),
                x11_display: Some(":0".into()),
                xdg_runtime_dir: Some("/run/user/1000".into()),
                disable_dbus_keyring: Some(true),
            })),
        )
        .await
        .unwrap();

        let dir = unique_tmp_dir("patch-file");
        let patch_path = dir.join("patch.json");
        std::fs::write(&patch_path, r#"{"enabled":false}"#).unwrap();
        run(
            &c,
            OpenShellCommand::Set(Box::new(OpenShellSetArgs {
                json: None,
                file: Some(patch_path),
                enabled: None,
                gateway_url: None,
                compute_driver: None,
                allow_unauthenticated: None,
                vcpus: None,
                memory_mib: None,
                overlay_disk_gib: None,
                default_egress: None,
                workspace_rw: None,
                display_enabled: None,
                display_backend: None,
                wayland_display: None,
                x11_display: None,
                xdg_runtime_dir: None,
                disable_dbus_keyring: None,
            })),
        )
        .await
        .unwrap();

        run(&c, OpenShellCommand::Reset).await.unwrap();
        run(&c, OpenShellCommand::Profile).await.unwrap();
        run(&c, OpenShellCommand::Lint { file: None })
            .await
            .unwrap();

        let policy_path = dir.join("policy.yaml");
        std::fs::write(&policy_path, "version: '1'\n").unwrap();
        run(
            &c,
            OpenShellCommand::Lint {
                file: Some(policy_path),
            },
        )
        .await
        .unwrap();
        run(&c, OpenShellCommand::Bundles).await.unwrap();

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn build_set_patch_rejects_empty_and_non_object_inputs() {
        let empty = OpenShellSetArgs {
            json: None,
            file: None,
            enabled: None,
            gateway_url: None,
            compute_driver: None,
            allow_unauthenticated: None,
            vcpus: None,
            memory_mib: None,
            overlay_disk_gib: None,
            default_egress: None,
            workspace_rw: None,
            display_enabled: None,
            display_backend: None,
            wayland_display: None,
            x11_display: None,
            xdg_runtime_dir: None,
            disable_dbus_keyring: None,
        };
        assert!(matches!(
            build_set_patch(empty),
            Err(CliError::InvalidInput(_))
        ));

        let non_obj = OpenShellSetArgs {
            json: Some("[]".into()),
            file: None,
            enabled: None,
            gateway_url: None,
            compute_driver: None,
            allow_unauthenticated: None,
            vcpus: None,
            memory_mib: None,
            overlay_disk_gib: None,
            default_egress: None,
            workspace_rw: None,
            display_enabled: None,
            display_backend: None,
            wayland_display: None,
            x11_display: None,
            xdg_runtime_dir: None,
            disable_dbus_keyring: None,
        };
        assert!(matches!(
            build_set_patch(non_obj),
            Err(CliError::InvalidInput(_))
        ));
    }

    #[test]
    fn resolve_agent_handles_all_variants_and_exclusivity() {
        let mut args = empty_sandbox_args();
        assert!(matches!(
            resolve_agent(&args),
            Err(CliError::InvalidInput(_))
        ));

        args.claude = true;
        assert_eq!(resolve_agent(&args).unwrap(), AgentKind::Claude);

        args.codex = true;
        assert!(matches!(
            resolve_agent(&args),
            Err(CliError::InvalidInput(_))
        ));

        args = empty_sandbox_args();
        args.agent = Some("antigravity".into());
        assert_eq!(resolve_agent(&args).unwrap(), AgentKind::Agy);
        assert_eq!(AgentKind::Agy.to_string(), "agy");
        assert_eq!(AgentKind::OpenCode.dotdir_rel(), ".config/opencode");

        args.agent = Some("invalid".into());
        assert!(matches!(
            resolve_agent(&args),
            Err(CliError::InvalidInput(_))
        ));
    }

    #[test]
    fn worktree_detection_keyring_seed_and_agy_settings() {
        let dir = unique_tmp_dir("helpers");
        let common = dir.join("repo/.git");
        let wt_meta = common.join("worktrees/wt-1");
        let wt_dir = dir.join("wt-1");
        std::fs::create_dir_all(&wt_meta).unwrap();
        std::fs::create_dir_all(&wt_dir).unwrap();
        std::fs::write(
            wt_dir.join(".git"),
            format!("gitdir: {}\n", wt_meta.display()),
        )
        .unwrap();

        let detected = detect_git_worktree(&wt_dir).unwrap();
        assert_eq!(detected.host_git_common, common);
        assert_eq!(detected.vm_git_dir, "/workspace/.git-common/worktrees/wt-1");

        let home = dir.join("home");
        let keyrings = ensure_vm_keyring(&home, AgentKind::Agy).unwrap();
        assert_eq!(
            std::fs::read_to_string(keyrings.join("default")).unwrap(),
            "login\n"
        );
        // Repeat call preserves existing files.
        ensure_vm_keyring(&home, AgentKind::Agy).unwrap();

        assert!(!ensure_agy_settings(&home).unwrap());
        let settings_path = home.join(".gemini/antigravity-cli/settings.json");
        std::fs::create_dir_all(settings_path.parent().unwrap()).unwrap();
        std::fs::write(&settings_path, "{}").unwrap();
        assert!(ensure_agy_settings(&home).unwrap());
        let doc: Value =
            serde_json::from_str(&std::fs::read_to_string(&settings_path).unwrap()).unwrap();
        assert_eq!(doc["colorScheme"], "solarized dark");
        assert_eq!(doc["enableTerminalSandbox"], false);
        assert!(!ensure_agy_settings(&home).unwrap());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn resolve_rootfs_and_github_token_priority() {
        let dir = unique_tmp_dir("image-tok");
        let xdg = dir.join("xdg");
        let xdg_img = xdg.join("openshell/agent-rootfs.tar.gz");
        let home_img = dir.join(".local/share/openshell/agent-rootfs.tar.gz");
        std::fs::create_dir_all(xdg_img.parent().unwrap()).unwrap();
        std::fs::create_dir_all(home_img.parent().unwrap()).unwrap();
        std::fs::write(&xdg_img, b"x").unwrap();
        std::fs::write(&home_img, b"h").unwrap();

        let explicit = dir.join("explicit.tar.gz");
        assert_eq!(
            resolve_rootfs_image(Some(&explicit), &dir, Some(&xdg)),
            Some(explicit)
        );
        assert_eq!(resolve_rootfs_image(None, &dir, Some(&xdg)), Some(xdg_img));
        assert_eq!(resolve_rootfs_image(None, &dir, None), Some(home_img));

        assert_eq!(
            resolve_github_token_with(|k| match k {
                "GH_TOKEN" => Some("primary".into()),
                "GITHUB_TOKEN" => Some("secondary".into()),
                _ => None,
            }),
            Some("primary".into())
        );
        assert_eq!(
            resolve_github_token_with(|k| match k {
                "GITHUB_TOKEN" => Some("secondary".into()),
                _ => None,
            }),
            Some("secondary".into())
        );
        assert_eq!(resolve_github_token_with(|_| None), None);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn sandbox_dry_run_and_launch_plan_redact_secrets() {
        let dir = unique_tmp_dir("sandbox");
        let home = dir.join("home");
        let config = dir.join("config");
        let workdir = dir.join("proj");
        std::fs::create_dir_all(home.join(".claude")).unwrap();
        std::fs::create_dir_all(home.join(".agents")).unwrap();
        std::fs::create_dir_all(&workdir).unwrap();

        let mut args = empty_sandbox_args();
        args.claude = true;
        args.dry_run = true;
        args.workdir = Some(workdir.clone());
        args.gateway = Some("https://gw.internal:17670".into());
        args.args = vec!["--resume".into()];

        let plan = build_launch_plan(
            &args,
            &workdir,
            &home,
            &config,
            None,
            Some("ghp-secret-value".into()),
        )
        .unwrap();
        assert_eq!(plan.mounts.len(), 3);
        assert_eq!(plan.mounts[2].target, "/sandbox/.agents");
        assert!(plan.mounts[2].read_only);
        assert!(plan.args.join(" ").contains("--env-from GH_TOKEN"));
        assert!(!plan.args.join(" ").contains("ghp-secret-value"));
        assert!(!plan
            .redacted_summary()
            .to_string()
            .contains("ghp-secret-value"));

        run_sandbox(args).await.unwrap();

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn sandbox_exec_via_api_run_handles_success_and_nonzero_exit() {
        let dir = unique_tmp_dir("exec");
        let server = MockServer::start().await;
        let c = client(&server);

        let mut ok_args = empty_sandbox_args();
        ok_args.codex = true;
        ok_args.keep = true;
        ok_args.workdir = Some(dir.clone());
        ok_args.openshell_bin = PathBuf::from("true");
        run(&c, OpenShellCommand::Sandbox(Box::new(ok_args)))
            .await
            .unwrap();

        let mut fail_args = empty_sandbox_args();
        fail_args.opencode = true;
        fail_args.workdir = Some(dir.clone());
        fail_args.openshell_bin = PathBuf::from("false");
        let err = run_sandbox(fail_args).await.unwrap_err();
        assert!(matches!(err, CliError::InvalidInput(_)));

        let _ = std::fs::remove_dir_all(&dir);
    }
}
