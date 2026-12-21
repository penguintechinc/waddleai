//! Local OpenShell sandbox launch planning, keyring seeding, and Orca overrides.
//!
//! Replaces the legacy `openshell-wrap-{claude,codex,agy,opencode}` wrappers,
//! `os-{claude,codex,agy,opencode}` shell aliases, and `setup-orca.sh` path
//! overrides with a single testable Rust API consumable by `penguind`.

use std::collections::BTreeMap;
use std::fmt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::str::FromStr;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::keychain::{resolve_github_token, SecretProvider};
use crate::{OpenShellClientProfile, OpenShellError};

/// Maximum bind mounts allowed by the OpenShell VM driver launch invariant.
pub const MAX_BIND_MOUNTS: usize = 3;

const LOGIN_KEYRING_SEED: &str =
    "[keyring]\ndisplay-name=login\nctime=0\nmtime=0\nlock-on-idle=false\nlock-after=false\n";

/// Coding agent CLI supported inside an OpenShell sandbox.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum AgentKind {
    Claude,
    Codex,
    Agy,
    OpenCode,
}

impl AgentKind {
    /// Executable name invoked inside the sandbox.
    pub fn binary_name(self) -> &'static str {
        match self {
            AgentKind::Claude => "claude",
            AgentKind::Codex => "codex",
            AgentKind::Agy => "agy",
            AgentKind::OpenCode => "opencode",
        }
    }

    /// Home-relative config directory mounted at `/sandbox/<dotdir>`.
    pub fn dotdir_rel(self) -> &'static str {
        match self {
            AgentKind::Claude => ".claude",
            AgentKind::Codex => ".codex",
            AgentKind::Agy => ".gemini",
            AgentKind::OpenCode => ".config/opencode",
        }
    }

    /// Key used in Orca's `agentCmdOverrides` configuration map.
    pub fn orca_key(self) -> &'static str {
        match self {
            AgentKind::Claude => "claude",
            AgentKind::Codex => "codex",
            AgentKind::Agy => "antigravity",
            AgentKind::OpenCode => "opencode",
        }
    }
}

impl fmt::Display for AgentKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.binary_name())
    }
}

impl FromStr for AgentKind {
    type Err = OpenShellError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_ascii_lowercase().as_str() {
            "claude" => Ok(AgentKind::Claude),
            "codex" => Ok(AgentKind::Codex),
            "agy" | "antigravity" => Ok(AgentKind::Agy),
            "opencode" => Ok(AgentKind::OpenCode),
            other => Err(OpenShellError::InvalidArgs(format!(
                "unknown agent '{other}' (expected claude, codex, agy, antigravity, or opencode)"
            ))),
        }
    }
}

/// Pinned OpenShell v0.1.12 release artifact metadata.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PinnedOpenShellAsset {
    pub component: &'static str,
    pub platform: &'static str,
    pub filename: &'static str,
    pub sha256: &'static str,
}

const PINNED_V0_1_12_ASSETS: &[PinnedOpenShellAsset] = &[
    PinnedOpenShellAsset {
        component: "cli",
        platform: "linux-amd64",
        filename: "openshell-x86_64-unknown-linux-musl.tar.gz",
        sha256: "c7a405a031cd2900d04a6489980a01653b6adac003b821dba0d5cc0e46240b5d",
    },
    PinnedOpenShellAsset {
        component: "cli",
        platform: "linux-arm64",
        filename: "openshell-aarch64-unknown-linux-musl.tar.gz",
        sha256: "8eb74835466f39ca82d053462441680704b858410eacc42a9d5d9b735ea9f6bd",
    },
    PinnedOpenShellAsset {
        component: "cli",
        platform: "darwin-arm64",
        filename: "openshell-aarch64-apple-darwin.tar.gz",
        sha256: "d0d13a5a7b8e7b6d9d2a51ea626325c5fbb4f061b01b822d45310346c2677041",
    },
    PinnedOpenShellAsset {
        component: "gateway",
        platform: "linux-amd64",
        filename: "openshell-gateway-x86_64-unknown-linux-gnu.tar.gz",
        sha256: "7bc66d05fce1f374f5d1b3a03b85ffb3feeb89a90c3caec60fed597b7577b6b5",
    },
    PinnedOpenShellAsset {
        component: "gateway",
        platform: "linux-arm64",
        filename: "openshell-gateway-aarch64-unknown-linux-gnu.tar.gz",
        sha256: "bff0f1361bcf15a30f87785aff6ae8882ed9a087662b0a57edb7fd008fdc1599",
    },
    PinnedOpenShellAsset {
        component: "gateway",
        platform: "darwin-arm64",
        filename: "openshell-gateway-aarch64-apple-darwin.tar.gz",
        sha256: "5b38d9f77a8ed0eee448dea8d2266dae0f4bbc880f6769e7604bf595c93ef6cc",
    },
    PinnedOpenShellAsset {
        component: "driver-vm",
        platform: "linux-amd64",
        filename: "openshell-driver-vm-x86_64-unknown-linux-gnu.tar.gz",
        sha256: "df6795e74153642dfcb41b4ea385029c9eff74f82f0acfc24cdd0f340a72fa46",
    },
    PinnedOpenShellAsset {
        component: "driver-vm",
        platform: "linux-arm64",
        filename: "openshell-driver-vm-aarch64-unknown-linux-gnu.tar.gz",
        sha256: "be0f8bf2e8372c045631424a1254cd7f22259cb6dc2a7f4c768cd0dd2ddf9e13",
    },
    PinnedOpenShellAsset {
        component: "driver-vm",
        platform: "darwin-arm64",
        filename: "openshell-driver-vm-aarch64-apple-darwin.tar.gz",
        sha256: "f1c11371e44e00e1597b40b822dfb88ef1939ec04836a08e0e515d2700f22788",
    },
];

/// Return all pinned OpenShell v0.1.12 assets with exact SHA256 checksums.
pub fn pinned_v0_1_12_assets() -> &'static [PinnedOpenShellAsset] {
    PINNED_V0_1_12_ASSETS
}

/// Look up a pinned OpenShell v0.1.12 release asset by component and platform.
pub fn lookup_pinned_asset(
    component: &str,
    platform: &str,
) -> Option<&'static PinnedOpenShellAsset> {
    PINNED_V0_1_12_ASSETS
        .iter()
        .find(|asset| asset.component == component && asset.platform == platform)
}

/// Host git common directory and in-VM `GIT_DIR` mapping for a linked git worktree.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorktreeMount {
    pub host_git_common: PathBuf,
    pub vm_git_dir: String,
}

/// Detect whether `workdir` is a linked git worktree via its `.git` pointer file.
pub fn detect_git_worktree(workdir: &Path) -> Option<WorktreeMount> {
    let dot_git = workdir.join(".git");
    if !dot_git.is_file() {
        return None;
    }
    let contents = std::fs::read_to_string(&dot_git).ok()?;
    let gitdir_line = contents
        .lines()
        .map(str::trim)
        .find_map(|line| line.strip_prefix("gitdir:"))?;
    let raw_gitdir = gitdir_line.trim();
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

/// Pre-seed an unlocked VM-local GNOME keyring directory under `~/<dotdir>/xdg-data/keyrings/`.
///
/// Existing keyring files are left untouched.
pub fn ensure_vm_keyring(home_dir: &Path, agent: AgentKind) -> Result<PathBuf, OpenShellError> {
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

/// Update `~/.gemini/antigravity-cli/settings.json` in place when it already exists.
///
/// Ensures `/workspace/project` is trusted, `colorScheme` is `"solarized dark"`,
/// and `enableTerminalSandbox` is `false`. Returns `Ok(true)` when updated.
pub fn ensure_agy_settings(home_dir: &Path) -> Result<bool, OpenShellError> {
    let settings_path = home_dir
        .join(".gemini")
        .join("antigravity-cli")
        .join("settings.json");
    if !settings_path.is_file() {
        return Ok(false);
    }

    let raw = std::fs::read_to_string(&settings_path)?;
    let mut doc: Value = serde_json::from_str(&raw)?;
    let obj = doc.as_object_mut().ok_or_else(|| {
        OpenShellError::InvalidProfile(format!(
            "expected JSON object in {}",
            settings_path.display()
        ))
    })?;

    let mut changed = false;
    let workspaces = obj
        .entry("trustedWorkspaces")
        .or_insert_with(|| Value::Array(Vec::new()));
    let arr = workspaces.as_array_mut().ok_or_else(|| {
        OpenShellError::InvalidProfile("trustedWorkspaces must be a JSON array".to_string())
    })?;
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
        write_atomic(&settings_path, rendered.as_bytes(), 0o600)?;
    }
    Ok(changed)
}

/// Bind mount serialized into OpenShell's `--driver-config-json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BindMount {
    #[serde(rename = "type")]
    pub mount_type: String,
    pub source: String,
    pub target: String,
    pub read_only: bool,
}

/// Inputs needed to construct a redacted OpenShell sandbox launch plan.
#[derive(Debug, Clone)]
pub struct SandboxLaunchRequest {
    pub agent: AgentKind,
    pub workdir: PathBuf,
    pub home_dir: PathBuf,
    pub config_dir: PathBuf,
    pub openshell_bin: PathBuf,
    pub image: Option<PathBuf>,
    pub policy: Option<PathBuf>,
    pub gateway_endpoint: Option<String>,
    pub keep: bool,
    pub passthrough_args: Vec<String>,
    pub git_author_name: Option<String>,
    pub git_author_email: Option<String>,
    pub keychain_service: String,
}

/// Fully assembled launch command separating secret env vars from argv.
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
    /// Render a JSON summary safe for stdout/logs with secret values stripped.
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

/// Resolve the sandbox rootfs image tarball path.
///
/// Priority: explicit path -> `OPENSHELL_SANDBOX_IMAGE` ->
/// `$XDG_DATA_HOME/openshell/agent-rootfs.tar.gz` ->
/// `~/.local/share/openshell/agent-rootfs.tar.gz`.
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

/// Build an OpenShell launch plan enforcing the `<= 3` bind mount invariant and
/// passing secrets exclusively via `secret_env` + `--env-from`.
pub fn build_launch_plan(
    req: &SandboxLaunchRequest,
    profile: Option<&OpenShellClientProfile>,
    secret_provider: &dyn SecretProvider,
) -> Result<SandboxLaunchPlan, OpenShellError> {
    let worktree = detect_git_worktree(&req.workdir);
    let mut mounts = vec![BindMount {
        mount_type: "bind".to_string(),
        source: req.workdir.display().to_string(),
        target: "/workspace/project".to_string(),
        read_only: false,
    }];

    let host_dotdir = req.home_dir.join(req.agent.dotdir_rel());
    if host_dotdir.exists() {
        mounts.push(BindMount {
            mount_type: "bind".to_string(),
            source: host_dotdir.display().to_string(),
            target: format!("/sandbox/{}", req.agent.dotdir_rel()),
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
        let host_agents = req.home_dir.join(".agents");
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
        return Err(OpenShellError::InvalidProfile(format!(
            "bind mount count {} exceeds maximum {}",
            mounts.len(),
            MAX_BIND_MOUNTS
        )));
    }

    let xdg_data_env = std::env::var_os("XDG_DATA_HOME").map(PathBuf::from);
    let resolved_image =
        resolve_rootfs_image(req.image.as_deref(), &req.home_dir, xdg_data_env.as_deref());
    let policy_path = req
        .policy
        .clone()
        .unwrap_or_else(|| req.config_dir.join("agent-policy.yaml"));

    let mut args = vec![
        "sandbox".to_string(),
        "run".to_string(),
        "--policy".to_string(),
        policy_path.display().to_string(),
    ];
    if let Some(ref img) = resolved_image {
        args.push("--image".to_string());
        args.push(img.display().to_string());
    }
    if let Some(endpoint) = req
        .gateway_endpoint
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        args.push("--gateway-endpoint".to_string());
        args.push(endpoint.to_string());
    }
    if !req.keep {
        args.push("--no-keep".to_string());
    }

    let driver_config = serde_json::to_string(&json!({
        "vm": {
            "mounts": &mounts,
        }
    }))?;
    args.push("--driver-config-json".to_string());
    args.push(driver_config);

    let sandbox_dotdir = format!("/sandbox/{}", req.agent.dotdir_rel());
    let mut plain_env: Vec<(String, String)> = vec![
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
    ];

    if let Some(wt) = worktree {
        plain_env.push(("GIT_DIR".to_string(), wt.vm_git_dir));
        plain_env.push((
            "GIT_WORK_TREE".to_string(),
            "/workspace/project".to_string(),
        ));
    }
    if let Some(name) = req
        .git_author_name
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        plain_env.push(("GIT_AUTHOR_NAME".to_string(), name.to_string()));
        plain_env.push(("GIT_COMMITTER_NAME".to_string(), name.to_string()));
    }
    if let Some(email) = req
        .git_author_email
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        plain_env.push(("GIT_AUTHOR_EMAIL".to_string(), email.to_string()));
        plain_env.push(("GIT_COMMITTER_EMAIL".to_string(), email.to_string()));
    }

    append_display_env(profile, &mut plain_env);

    for (key, value) in plain_env {
        args.push("--env".to_string());
        args.push(format!("{key}={value}"));
    }

    let mut secret_env = Vec::new();
    if let Some(token) = resolve_github_token(&req.keychain_service, secret_provider) {
        secret_env.push(("GH_TOKEN".to_string(), token));
        args.push("--env-from".to_string());
        args.push("GH_TOKEN".to_string());
    }

    let inner_script = format!(
        "eval \"$(gnome-keyring-daemon --start --components=secrets 2>/dev/null || true)\" && cd /workspace/project && exec {} \"$@\"",
        req.agent.binary_name()
    );
    args.push("--".to_string());
    args.push("dbus-run-session".to_string());
    args.push("--".to_string());
    args.push("sh".to_string());
    args.push("-c".to_string());
    args.push(inner_script);
    args.push("--".to_string());
    args.extend(req.passthrough_args.iter().cloned());

    Ok(SandboxLaunchPlan {
        program: req.openshell_bin.clone(),
        args,
        secret_env,
        mounts,
        resolved_image,
        policy_path,
    })
}

/// Spawn the OpenShell CLI using the prepared plan, inheriting stdio.
pub fn execute_launch_plan(plan: &SandboxLaunchPlan) -> Result<i32, OpenShellError> {
    let status = Command::new(&plan.program)
        .args(&plan.args)
        .envs(plan.secret_env.iter().cloned())
        .stdin(Stdio::inherit())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit())
        .status()?;
    Ok(status.code().unwrap_or(1))
}

/// Atomically write `gateway.toml` and `agent-policy.yaml` into `config_dir` (`0644`).
pub fn materialize_profile_files(
    profile: &OpenShellClientProfile,
    config_dir: &Path,
) -> Result<(PathBuf, PathBuf), OpenShellError> {
    std::fs::create_dir_all(config_dir)?;
    let gateway_path = config_dir.join("gateway.toml");
    let policy_path = config_dir.join("agent-policy.yaml");

    let gateway_toml = ensure_trailing_newline(profile.render_client_toml());
    let policy_yaml = ensure_trailing_newline(profile.agent_policy_yaml.clone());

    write_atomic(&gateway_path, gateway_toml.as_bytes(), 0o644)?;
    write_atomic(&policy_path, policy_yaml.as_bytes(), 0o644)?;
    Ok((gateway_path, policy_path))
}

/// Build the Orca `agentCmdOverrides` mapping targeting `penguind`.
pub fn orca_agent_cmd_overrides(penguind_bin: &str) -> BTreeMap<String, String> {
    let mut map = BTreeMap::new();
    for agent in [
        AgentKind::Claude,
        AgentKind::Codex,
        AgentKind::Agy,
        AgentKind::OpenCode,
    ] {
        map.insert(
            agent.orca_key().to_string(),
            format!("{penguind_bin} waddleai sandbox --{}", agent.binary_name()),
        );
    }
    map
}

fn append_display_env(profile: Option<&OpenShellClientProfile>, out: &mut Vec<(String, String)>) {
    let display = profile.map(|p| &p.display);
    let enabled = display
        .and_then(|d| d.get("enabled"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let backend = display
        .and_then(|d| d.get("backend"))
        .and_then(Value::as_str)
        .unwrap_or("wayland");
    let disable_dbus_headless = display
        .and_then(|d| d.get("disable_dbus_keyring_when_headless"))
        .and_then(Value::as_bool)
        .unwrap_or(true);

    if enabled && backend != "headless" {
        if let Some(runtime_dir) = display
            .and_then(|d| d.get("xdg_runtime_dir"))
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
        {
            out.push(("XDG_RUNTIME_DIR".to_string(), runtime_dir.to_string()));
        }
        if backend == "wayland" {
            if let Some(wayland) = display
                .and_then(|d| d.get("wayland_display"))
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
            {
                out.push(("WAYLAND_DISPLAY".to_string(), wayland.to_string()));
            }
        }
        if let Some(x11_display) = display
            .and_then(|d| d.get("x11_display"))
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
        {
            out.push(("DISPLAY".to_string(), x11_display.to_string()));
        }
    } else if disable_dbus_headless {
        out.push(("DBUS_SESSION_BUS_ADDRESS".to_string(), String::new()));
    }
}

fn ensure_trailing_newline(mut text: String) -> String {
    if !text.is_empty() && !text.ends_with('\n') {
        text.push('\n');
    }
    text
}

fn write_file_if_absent_0600(path: &Path, content: &str) -> Result<(), OpenShellError> {
    if path.exists() {
        return Ok(());
    }
    write_atomic(path, content.as_bytes(), 0o600)
}

fn write_atomic(path: &Path, bytes: &[u8], mode: u32) -> Result<(), OpenShellError> {
    let parent = path.parent().ok_or_else(|| {
        OpenShellError::InvalidProfile(format!("no parent for {}", path.display()))
    })?;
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
    use crate::keychain::{InMemorySecretProvider, DEFAULT_KEYCHAIN_SERVICE};

    fn unique_tmp_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "waddleai-openshell-sandbox-{label}-{}",
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn sample_profile(display: Value) -> OpenShellClientProfile {
        OpenShellClientProfile {
            public_id: "22222222-2222-4222-8222-222222222222".to_string(),
            enabled: true,
            gateway_url: "grpcs://openshell.internal:17670".to_string(),
            spiffe_id: "spiffe://penguintech.io/alpha/waddleai-openshell".to_string(),
            policy_name: "penguintech-agent-default".to_string(),
            compute_driver: "vm".to_string(),
            enforce_waddleai_proxy: true,
            compute: json!({}),
            network: json!({}),
            credentials: json!({}),
            filesystem: json!({}),
            display,
            landlock: json!({}),
            safe_fetch: json!({}),
            sandbox_runtime: json!({}),
            allowed_binaries: vec![],
            gateway_toml: "[openshell]\nversion = 2".to_string(),
            agent_policy_yaml: "version: '1'\nname: penguintech-agent-default".to_string(),
        }
    }

    fn base_request(
        workdir: PathBuf,
        home_dir: PathBuf,
        config_dir: PathBuf,
    ) -> SandboxLaunchRequest {
        SandboxLaunchRequest {
            agent: AgentKind::Claude,
            workdir,
            home_dir,
            config_dir,
            openshell_bin: PathBuf::from("openshell"),
            image: None,
            policy: None,
            gateway_endpoint: None,
            keep: false,
            passthrough_args: vec!["--resume".to_string()],
            git_author_name: Some("Alice Dev".to_string()),
            git_author_email: Some("alice@example.com".to_string()),
            keychain_service: DEFAULT_KEYCHAIN_SERVICE.to_string(),
        }
    }

    #[test]
    fn agent_kind_roundtrips_and_mappings() {
        assert_eq!(AgentKind::from_str("claude").unwrap(), AgentKind::Claude);
        assert_eq!(AgentKind::from_str("codex").unwrap(), AgentKind::Codex);
        assert_eq!(AgentKind::from_str("agy").unwrap(), AgentKind::Agy);
        assert_eq!(AgentKind::from_str("antigravity").unwrap(), AgentKind::Agy);
        assert_eq!(
            AgentKind::from_str("OPENCODE").unwrap(),
            AgentKind::OpenCode
        );
        assert!(matches!(
            AgentKind::from_str("unknown"),
            Err(OpenShellError::InvalidArgs(_))
        ));

        assert_eq!(AgentKind::Agy.binary_name(), "agy");
        assert_eq!(AgentKind::Agy.dotdir_rel(), ".gemini");
        assert_eq!(AgentKind::Agy.orca_key(), "antigravity");
        assert_eq!(AgentKind::OpenCode.dotdir_rel(), ".config/opencode");
        assert_eq!(AgentKind::Claude.to_string(), "claude");
    }

    #[test]
    fn pinned_assets_contain_all_nine_entries() {
        let assets = pinned_v0_1_12_assets();
        assert_eq!(assets.len(), 9);
        assert_eq!(
            lookup_pinned_asset("cli", "linux-amd64").unwrap().filename,
            "openshell-x86_64-unknown-linux-musl.tar.gz"
        );
        assert_eq!(
            lookup_pinned_asset("gateway", "linux-arm64")
                .unwrap()
                .sha256,
            "bff0f1361bcf15a30f87785aff6ae8882ed9a087662b0a57edb7fd008fdc1599"
        );
        assert_eq!(
            lookup_pinned_asset("driver-vm", "darwin-arm64")
                .unwrap()
                .filename,
            "openshell-driver-vm-aarch64-apple-darwin.tar.gz"
        );
        assert!(lookup_pinned_asset("cli", "windows-amd64").is_none());
    }

    #[test]
    fn detect_git_worktree_parses_pointer_file() {
        let dir = unique_tmp_dir("worktree");
        let common = dir.join("repo/.git");
        let wt_meta = common.join("worktrees/feat-a");
        let wt_dir = dir.join("worktree-a");
        std::fs::create_dir_all(&wt_meta).unwrap();
        std::fs::create_dir_all(&wt_dir).unwrap();
        std::fs::write(
            wt_dir.join(".git"),
            format!("gitdir: {}\n", wt_meta.display()),
        )
        .unwrap();

        let detected = detect_git_worktree(&wt_dir).unwrap();
        assert_eq!(detected.host_git_common, common);
        assert_eq!(
            detected.vm_git_dir,
            "/workspace/.git-common/worktrees/feat-a"
        );

        // Regular repo directory with .git folder returns None.
        let normal_repo = dir.join("normal");
        std::fs::create_dir_all(normal_repo.join(".git")).unwrap();
        assert!(detect_git_worktree(&normal_repo).is_none());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[cfg(unix)]
    #[test]
    fn ensure_vm_keyring_creates_mode_0700_dir_and_0600_seeds() {
        use std::os::unix::fs::PermissionsExt;

        let dir = unique_tmp_dir("keyring");
        let keyrings = ensure_vm_keyring(&dir, AgentKind::Agy).unwrap();
        assert_eq!(
            std::fs::metadata(&keyrings).unwrap().permissions().mode() & 0o777,
            0o700
        );
        let default_file = keyrings.join("default");
        let login_file = keyrings.join("login.keyring");
        assert_eq!(std::fs::read_to_string(&default_file).unwrap(), "login\n");
        assert!(std::fs::read_to_string(&login_file)
            .unwrap()
            .contains("lock-on-idle=false"));
        assert_eq!(
            std::fs::metadata(&login_file).unwrap().permissions().mode() & 0o777,
            0o600
        );

        // Existing seed is preserved on repeat call.
        std::fs::write(&default_file, "custom\n").unwrap();
        ensure_vm_keyring(&dir, AgentKind::Agy).unwrap();
        assert_eq!(std::fs::read_to_string(&default_file).unwrap(), "custom\n");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn ensure_agy_settings_updates_only_when_present() {
        let dir = unique_tmp_dir("agy");
        assert!(!ensure_agy_settings(&dir).unwrap());

        let settings_dir = dir.join(".gemini/antigravity-cli");
        std::fs::create_dir_all(&settings_dir).unwrap();
        let settings_path = settings_dir.join("settings.json");
        std::fs::write(&settings_path, r#"{"trustedWorkspaces":["/tmp/other"]}"#).unwrap();

        assert!(ensure_agy_settings(&dir).unwrap());
        let updated: Value =
            serde_json::from_str(&std::fs::read_to_string(&settings_path).unwrap()).unwrap();
        assert_eq!(updated["colorScheme"], "solarized dark");
        assert_eq!(updated["enableTerminalSandbox"], false);
        assert!(updated["trustedWorkspaces"]
            .as_array()
            .unwrap()
            .contains(&json!("/workspace/project")));

        // Second call is idempotent.
        assert!(!ensure_agy_settings(&dir).unwrap());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn resolve_rootfs_image_respects_priority() {
        let dir = unique_tmp_dir("image");
        let xdg = dir.join("xdg");
        let xdg_img = xdg.join("openshell/agent-rootfs.tar.gz");
        let home_img = dir.join(".local/share/openshell/agent-rootfs.tar.gz");
        std::fs::create_dir_all(xdg_img.parent().unwrap()).unwrap();
        std::fs::create_dir_all(home_img.parent().unwrap()).unwrap();
        std::fs::write(&xdg_img, b"xdg").unwrap();
        std::fs::write(&home_img, b"home").unwrap();

        let explicit = dir.join("explicit.tar.gz");
        assert_eq!(
            resolve_rootfs_image(Some(&explicit), &dir, Some(&xdg)),
            Some(explicit)
        );
        assert_eq!(resolve_rootfs_image(None, &dir, Some(&xdg)), Some(xdg_img));
        assert_eq!(resolve_rootfs_image(None, &dir, None), Some(home_img));

        let empty_home = unique_tmp_dir("image-empty");
        assert_eq!(resolve_rootfs_image(None, &empty_home, None), None);

        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::remove_dir_all(&empty_home);
    }

    #[test]
    fn build_launch_plan_worktree_and_secret_hygiene() {
        let dir = unique_tmp_dir("plan-wt");
        let home = dir.join("home");
        let config = dir.join("config");
        let common = dir.join("repo/.git");
        let wt_meta = common.join("worktrees/ws1");
        let workdir = dir.join("ws1");
        std::fs::create_dir_all(home.join(".claude")).unwrap();
        std::fs::create_dir_all(home.join(".agents")).unwrap();
        std::fs::create_dir_all(&wt_meta).unwrap();
        std::fs::create_dir_all(&workdir).unwrap();
        std::fs::write(
            workdir.join(".git"),
            format!("gitdir: {}\n", wt_meta.display()),
        )
        .unwrap();

        let mut secrets = InMemorySecretProvider::new();
        secrets.insert(DEFAULT_KEYCHAIN_SERVICE, "GH_TOKEN", "ghp-super-secret");

        let mut req = base_request(workdir, home, config);
        req.gateway_endpoint = Some("https://gw.internal:17670".to_string());
        let profile = sample_profile(json!({
            "enabled": false,
            "backend": "wayland",
            "disable_dbus_keyring_when_headless": true,
        }));

        let plan = build_launch_plan(&req, Some(&profile), &secrets).unwrap();
        assert_eq!(plan.mounts.len(), 3);
        assert_eq!(plan.mounts[0].target, "/workspace/project");
        assert_eq!(plan.mounts[1].target, "/sandbox/.claude");
        assert_eq!(plan.mounts[2].target, "/workspace/.git-common");
        assert!(!plan.mounts[2].read_only);

        let args_joined = plan.args.join(" ");
        assert!(args_joined.contains("--no-keep"));
        assert!(args_joined.contains("--gateway-endpoint https://gw.internal:17670"));
        assert!(args_joined.contains("--env-from GH_TOKEN"));
        assert!(args_joined.contains("DBUS_SESSION_BUS_ADDRESS="));
        assert!(args_joined.contains("GIT_DIR=/workspace/.git-common/worktrees/ws1"));
        assert!(args_joined.contains("dbus-run-session"));
        assert!(!args_joined.contains("ghp-super-secret"));

        let summary = plan.redacted_summary();
        let summary_str = summary.to_string();
        assert!(summary_str.contains("GH_TOKEN"));
        assert!(!summary_str.contains("ghp-super-secret"));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn build_launch_plan_agents_ro_and_display_forwarding() {
        let dir = unique_tmp_dir("plan-agents");
        let home = dir.join("home");
        let config = dir.join("config");
        let workdir = dir.join("project");
        std::fs::create_dir_all(home.join(".codex")).unwrap();
        std::fs::create_dir_all(home.join(".agents")).unwrap();
        std::fs::create_dir_all(&workdir).unwrap();

        let mut req = base_request(workdir, home, config);
        req.agent = AgentKind::Codex;
        req.keep = true;
        req.image = Some(dir.join("custom-rootfs.tar.gz"));
        let profile = sample_profile(json!({
            "enabled": true,
            "backend": "wayland",
            "wayland_display": "wayland-0",
            "x11_display": ":0",
            "xdg_runtime_dir": "/run/user/1000",
        }));

        let plan = build_launch_plan(&req, Some(&profile), &InMemorySecretProvider::new()).unwrap();
        assert_eq!(plan.mounts.len(), 3);
        assert_eq!(plan.mounts[2].target, "/sandbox/.agents");
        assert!(plan.mounts[2].read_only);

        let args_joined = plan.args.join(" ");
        assert!(!args_joined.contains("--no-keep"));
        assert!(args_joined.contains("WAYLAND_DISPLAY=wayland-0"));
        assert!(args_joined.contains("DISPLAY=:0"));
        assert!(args_joined.contains("XDG_RUNTIME_DIR=/run/user/1000"));
        assert!(!args_joined.contains("DBUS_SESSION_BUS_ADDRESS="));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn materialize_profile_files_and_orca_overrides() {
        let dir = unique_tmp_dir("materialize");
        let profile = sample_profile(json!({}));
        let (gw, pol) = materialize_profile_files(&profile, &dir).unwrap();
        assert!(std::fs::read_to_string(&gw).unwrap().ends_with('\n'));
        assert!(std::fs::read_to_string(&pol)
            .unwrap()
            .contains("version: '1'"));

        let overrides = orca_agent_cmd_overrides("/usr/local/bin/penguind");
        assert_eq!(overrides.len(), 4);
        assert_eq!(
            overrides.get("claude").map(String::as_str),
            Some("/usr/local/bin/penguind waddleai sandbox --claude")
        );
        assert_eq!(
            overrides.get("antigravity").map(String::as_str),
            Some("/usr/local/bin/penguind waddleai sandbox --agy")
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[cfg(unix)]
    #[test]
    fn execute_launch_plan_returns_child_exit_code() {
        let plan = SandboxLaunchPlan {
            program: PathBuf::from("sh"),
            args: vec!["-c".to_string(), "exit 7".to_string()],
            secret_env: vec![],
            mounts: vec![],
            resolved_image: None,
            policy_path: PathBuf::from("agent-policy.yaml"),
        };
        assert_eq!(execute_launch_plan(&plan).unwrap(), 7);
    }
}
