//! Host secret resolution for OpenShell gateway and sandbox launches.
//!
//! Replaces the legacy `openshell-keychain-env.sh` helper with typed Rust
//! lookup ordering and strict Unix permission checks:
//!
//! 1. Process environment variable (non-empty)
//! 2. OS keychain (`secret-tool` on Linux, `security` on macOS)
//! 3. Local `0600` fallback file (`keys_file` or `~/.config/openshell/keys.env`)
//! 4. `gh auth token` for `GITHUB_TOKEN` only when `allow_gh_cli_fallback` is true
//!
//! Secret values are never logged or placed on child command lines.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::process::Command;

use tracing::{debug, warn};

use crate::OpenShellClientProfile;

/// Default OS keychain service name used by PenguinTech OpenShell tooling.
pub const DEFAULT_KEYCHAIN_SERVICE: &str = "penguintech-openshell";

/// Default gateway credential key names when a profile does not list custom bindings.
pub const DEFAULT_KEY_NAMES: &[&str] = &[
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GITHUB_TOKEN",
];

/// Abstraction for fetching named secrets without hardcoding OS keychain calls.
pub trait SecretProvider: Send + Sync {
    /// Look up `account` under `service`, returning `None` when absent or unusable.
    fn get_secret(&self, service: &str, account: &str) -> Option<String>;
}

/// Production secret provider backed by environment variables, OS keychain,
/// a mode-`0600` `keys.env` fallback file, and optional `gh auth token`.
#[derive(Debug, Clone)]
pub struct HostSecretProvider {
    /// Optional explicit path to the local `keys.env` fallback file.
    pub keys_file: Option<PathBuf>,
    /// Allow falling back to `gh auth token` when resolving `GITHUB_TOKEN`.
    pub allow_gh_cli_fallback: bool,
}

impl Default for HostSecretProvider {
    fn default() -> Self {
        Self {
            keys_file: None,
            allow_gh_cli_fallback: true,
        }
    }
}

impl HostSecretProvider {
    /// Construct a host provider with an optional fallback file and `gh` fallback toggle.
    pub fn new(keys_file: Option<PathBuf>, allow_gh_cli_fallback: bool) -> Self {
        Self {
            keys_file,
            allow_gh_cli_fallback,
        }
    }

    fn effective_keys_file(&self) -> Option<PathBuf> {
        self.keys_file.clone().or_else(default_keys_env_path)
    }

    fn lookup_keychain(service: &str, account: &str) -> Option<String> {
        #[cfg(target_os = "linux")]
        {
            let output = Command::new("secret-tool")
                .args(["lookup", "service", service, "account", account])
                .output()
                .ok()?;
            non_empty_stdout(&output)
        }
        #[cfg(target_os = "macos")]
        {
            let output = Command::new("security")
                .args(["find-generic-password", "-s", service, "-a", account, "-w"])
                .output()
                .ok()?;
            non_empty_stdout(&output)
        }
        #[cfg(not(any(target_os = "linux", target_os = "macos")))]
        {
            let _ = (service, account);
            None
        }
    }

    fn lookup_gh_cli_token() -> Option<String> {
        let output = Command::new("gh").args(["auth", "token"]).output().ok()?;
        non_empty_stdout(&output)
    }
}

impl SecretProvider for HostSecretProvider {
    fn get_secret(&self, service: &str, account: &str) -> Option<String> {
        if let Some(trimmed) = std::env::var(account)
            .ok()
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
        {
            return Some(trimmed);
        }

        if let Some(val) = Self::lookup_keychain(service, account) {
            return Some(val);
        }

        if let Some(val) = self
            .effective_keys_file()
            .and_then(|path| read_keys_env_file(&path, account))
        {
            return Some(val);
        }

        if account == "GITHUB_TOKEN" && self.allow_gh_cli_fallback {
            return Self::lookup_gh_cli_token();
        }

        None
    }
}

/// Deterministic in-memory [`SecretProvider`] for offline unit tests.
#[derive(Debug, Clone, Default)]
pub struct InMemorySecretProvider {
    entries: HashMap<(String, String), String>,
}

impl InMemorySecretProvider {
    /// Create an empty in-memory secret store.
    pub fn new() -> Self {
        Self::default()
    }

    /// Insert or replace a secret value for `(service, account)`.
    pub fn insert(
        &mut self,
        service: impl Into<String>,
        account: impl Into<String>,
        value: impl Into<String>,
    ) {
        self.entries
            .insert((service.into(), account.into()), value.into());
    }
}

impl SecretProvider for InMemorySecretProvider {
    fn get_secret(&self, service: &str, account: &str) -> Option<String> {
        self.entries
            .get(&(service.to_string(), account.to_string()))
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
    }
}

/// Parse `key` from `KEY=VALUE` lines in `contents`.
///
/// Ignores blank lines and `#` comments, strips surrounding whitespace and
/// optional matching single or double quotes, and returns the last matching entry
/// without logging secret values.
pub fn parse_keys_env(contents: &str, key: &str) -> Option<String> {
    let mut found: Option<String> = None;
    for raw_line in contents.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let line = line
            .strip_prefix("export ")
            .map(str::trim_start)
            .unwrap_or(line);
        let Some((name, raw_val)) = line.split_once('=') else {
            continue;
        };
        if name.trim() != key {
            continue;
        }
        let val = strip_matching_quotes(raw_val.trim());
        found = if val.is_empty() {
            None
        } else {
            Some(val.to_string())
        };
    }
    found
}

/// Read `key` from a local fallback file, refusing world/group-readable files on Unix.
pub fn read_keys_env_file(path: &Path, key: &str) -> Option<String> {
    let metadata = std::fs::metadata(path).ok()?;
    if !metadata.is_file() {
        return None;
    }

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = metadata.permissions().mode();
        if mode & 0o077 != 0 {
            warn!(
                path = %path.display(),
                mode = format!("{:04o}", mode & 0o777),
                "refusing insecure keys.env fallback file; expected mode 0600"
            );
            return None;
        }
    }

    let contents = std::fs::read_to_string(path).ok()?;
    parse_keys_env(&contents, key)
}

/// Resolve gateway secret key-value pairs to pass via child process `Command::envs(...)`.
///
/// Never places secret values in argv or logs.
pub fn resolve_gateway_secrets(
    profile: Option<&OpenShellClientProfile>,
    service: &str,
    provider: &dyn SecretProvider,
) -> Vec<(String, String)> {
    let effective_service = if !service.trim().is_empty() {
        service.trim()
    } else {
        profile
            .and_then(|p| p.credentials.get("keychain_service"))
            .and_then(|v| v.as_str())
            .filter(|s| !s.trim().is_empty())
            .unwrap_or(DEFAULT_KEYCHAIN_SERVICE)
    };

    let key_names = collect_key_names(profile);
    let mut resolved = Vec::new();
    for name in key_names {
        if let Some(val) = provider.get_secret(effective_service, &name) {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                resolved.push((name, trimmed.to_string()));
            }
        }
    }
    debug!(
        count = resolved.len(),
        service = effective_service,
        "resolved OpenShell gateway secrets"
    );
    resolved
}

/// Resolve a GitHub token, preferring `GH_TOKEN` over `GITHUB_TOKEN`.
pub fn resolve_github_token(service: &str, provider: &dyn SecretProvider) -> Option<String> {
    for account in ["GH_TOKEN", "GITHUB_TOKEN"] {
        if let Some(val) = provider.get_secret(service, account) {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                return Some(trimmed.to_string());
            }
        }
    }
    None
}

fn collect_key_names(profile: Option<&OpenShellClientProfile>) -> Vec<String> {
    let mut names = Vec::new();
    let mut seen = HashSet::new();

    if let Some(arr) = profile
        .and_then(|p| p.credentials.get("keys"))
        .and_then(|v| v.as_array())
    {
        for entry in arr {
            if let Some(name) = entry.get("name").and_then(|v| v.as_str()) {
                let trimmed = name.trim();
                if !trimmed.is_empty() && seen.insert(trimmed.to_string()) {
                    names.push(trimmed.to_string());
                }
            }
        }
    }

    if names.is_empty() {
        return DEFAULT_KEY_NAMES.iter().map(|s| (*s).to_string()).collect();
    }
    names
}

fn default_keys_env_path() -> Option<PathBuf> {
    if let Some(xdg) = std::env::var_os("XDG_CONFIG_HOME").filter(|s| !s.is_empty()) {
        return Some(PathBuf::from(xdg).join("openshell").join("keys.env"));
    }
    let home = std::env::var_os("HOME").filter(|s| !s.is_empty())?;
    Some(
        PathBuf::from(home)
            .join(".config")
            .join("openshell")
            .join("keys.env"),
    )
}

fn strip_matching_quotes(value: &str) -> &str {
    let bytes = value.as_bytes();
    if bytes.len() >= 2
        && ((bytes[0] == b'"' && bytes[bytes.len() - 1] == b'"')
            || (bytes[0] == b'\'' && bytes[bytes.len() - 1] == b'\''))
    {
        &value[1..value.len() - 1]
    } else {
        value
    }
}

fn non_empty_stdout(output: &std::process::Output) -> Option<String> {
    if !output.status.success() {
        return None;
    }
    let text = std::str::from_utf8(&output.stdout).ok()?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn unique_tmp_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "waddleai-openshell-keychain-{label}-{}",
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn profile_with_keys(keys: serde_json::Value) -> OpenShellClientProfile {
        OpenShellClientProfile {
            public_id: "11111111-1111-4111-8111-111111111111".to_string(),
            enabled: true,
            gateway_url: "grpcs://openshell.internal:17670".to_string(),
            spiffe_id: "spiffe://penguintech.io/alpha/waddleai-openshell".to_string(),
            policy_name: "penguintech-agent-default".to_string(),
            compute_driver: "vm".to_string(),
            enforce_waddleai_proxy: true,
            compute: json!({}),
            network: json!({}),
            credentials: keys,
            filesystem: json!({}),
            display: json!({}),
            landlock: json!({}),
            safe_fetch: json!({}),
            sandbox_runtime: json!({}),
            allowed_binaries: vec![],
            gateway_toml: String::new(),
            agent_policy_yaml: String::new(),
        }
    }

    #[test]
    fn parse_keys_env_handles_comments_quotes_and_last_match() {
        let input = r#"
# Leading comment

OPENAI_API_KEY = "sk-first"
MALFORMED_LINE
export GEMINI_API_KEY='gm-secret'
OPENAI_API_KEY=sk-last
ANTHROPIC_API_KEY="ant-keep"
ANTHROPIC_API_KEY=""
EMPTY_KEY=
"#;
        assert_eq!(
            parse_keys_env(input, "OPENAI_API_KEY"),
            Some("sk-last".into())
        );
        assert_eq!(
            parse_keys_env(input, "GEMINI_API_KEY"),
            Some("gm-secret".into())
        );
        assert_eq!(parse_keys_env(input, "ANTHROPIC_API_KEY"), None);
        assert_eq!(parse_keys_env(input, "EMPTY_KEY"), None);
        assert_eq!(parse_keys_env(input, "MISSING"), None);
    }

    #[cfg(unix)]
    #[test]
    fn read_keys_env_file_enforces_0600_permissions() {
        use std::os::unix::fs::PermissionsExt;

        let dir = unique_tmp_dir("perms");
        let path = dir.join("keys.env");
        std::fs::write(&path, "OPENAI_API_KEY=sk-from-file\n").unwrap();

        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert_eq!(read_keys_env_file(&path, "OPENAI_API_KEY"), None);

        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o640)).unwrap();
        assert_eq!(read_keys_env_file(&path, "OPENAI_API_KEY"), None);

        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
        assert_eq!(
            read_keys_env_file(&path, "OPENAI_API_KEY"),
            Some("sk-from-file".into())
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn read_keys_env_file_returns_none_for_missing_or_directory() {
        let dir = unique_tmp_dir("missing");
        assert_eq!(read_keys_env_file(&dir, "OPENAI_API_KEY"), None);
        assert_eq!(
            read_keys_env_file(&dir.join("absent.env"), "OPENAI_API_KEY"),
            None
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[cfg(unix)]
    #[test]
    fn host_provider_prefers_env_over_keys_file() {
        use std::os::unix::fs::PermissionsExt;

        let dir = unique_tmp_dir("priority");
        let keys_path = dir.join("keys.env");
        let key_name = format!("WADDLEAI_TEST_SECRET_{}", uuid::Uuid::new_v4().simple());
        std::fs::write(&keys_path, format!("{key_name}=from-file\n")).unwrap();
        std::fs::set_permissions(&keys_path, std::fs::Permissions::from_mode(0o600)).unwrap();

        let provider = HostSecretProvider::new(Some(keys_path), false);
        assert_eq!(
            provider.get_secret("nonexistent-svc-for-test", &key_name),
            Some("from-file".into())
        );

        std::env::set_var(&key_name, "from-env");
        let got = provider.get_secret("nonexistent-svc-for-test", &key_name);
        std::env::remove_var(&key_name);
        assert_eq!(got, Some("from-env".into()));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn resolve_gateway_secrets_uses_profile_keys_and_defaults() {
        let mut provider = InMemorySecretProvider::new();
        provider.insert(DEFAULT_KEYCHAIN_SERVICE, "ANTHROPIC_API_KEY", "ant-1");
        provider.insert(DEFAULT_KEYCHAIN_SERVICE, "GITHUB_TOKEN", "gh-1");
        provider.insert("custom-svc", "CUSTOM_KEY", "cust-1");

        let default_pairs = resolve_gateway_secrets(None, DEFAULT_KEYCHAIN_SERVICE, &provider);
        assert_eq!(
            default_pairs,
            vec![
                ("ANTHROPIC_API_KEY".to_string(), "ant-1".to_string()),
                ("GITHUB_TOKEN".to_string(), "gh-1".to_string()),
            ]
        );

        let profile = profile_with_keys(json!({
            "keychain_service": "custom-svc",
            "keys": [
                {"name": "CUSTOM_KEY"},
                {"name": "CUSTOM_KEY"},
                {"name": "ABSENT_KEY"}
            ]
        }));
        let custom_pairs = resolve_gateway_secrets(Some(&profile), "", &provider);
        assert_eq!(
            custom_pairs,
            vec![("CUSTOM_KEY".to_string(), "cust-1".to_string())]
        );
    }

    #[test]
    fn resolve_github_token_prefers_gh_token_over_github_token() {
        let mut provider = InMemorySecretProvider::new();
        assert_eq!(
            resolve_github_token(DEFAULT_KEYCHAIN_SERVICE, &provider),
            None
        );

        provider.insert(DEFAULT_KEYCHAIN_SERVICE, "GITHUB_TOKEN", "gh-fallback");
        assert_eq!(
            resolve_github_token(DEFAULT_KEYCHAIN_SERVICE, &provider),
            Some("gh-fallback".into())
        );

        provider.insert(DEFAULT_KEYCHAIN_SERVICE, "GH_TOKEN", "gh-primary");
        assert_eq!(
            resolve_github_token(DEFAULT_KEYCHAIN_SERVICE, &provider),
            Some("gh-primary".into())
        );
    }

    #[test]
    fn in_memory_provider_ignores_blank_values() {
        let mut provider = InMemorySecretProvider::new();
        provider.insert("svc", "KEY", "   ");
        assert_eq!(provider.get_secret("svc", "KEY"), None);
    }
}
