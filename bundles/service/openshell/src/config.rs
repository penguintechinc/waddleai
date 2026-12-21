//! Canonical OpenShell configuration defaults, deep-merge, validation, and broker handlers.
//! Synchronized with `shared/utils/openshell_config.py` and PenguinTech Schema v2 / Policy v1.

use crate::enums::{ComputeDriverCode, LandlockCompatCode};
use crate::policy::{lint_policy, render_agent_policy_yaml, render_gateway_toml, sha256_hex};
use crate::storage::{next_public_id, ServiceHost};
use serde_json::{json, Map, Value};
use std::net::IpAddr;

/// Default bundled OpenShell gateway gRPC endpoint inside the cluster.
pub const DEFAULT_GATEWAY_URL: &str = "http://waddleai-openshell:17670";
/// Default SPIFFE identity reserved for the OpenShell gateway service.
pub const DEFAULT_SPIFFE_ID: &str = "spiffe://penguintech.io/default/waddleai-openshell";
/// Hard upper bound on sandbox bind mounts enforced across OpenShell policies.
pub const MAX_BIND_MOUNTS: i64 = 3;

const VALID_COMPUTE_DRIVERS: &[&str] = &["vm", "kata-clh", "docker", "podman"];
const VALID_POLICY_DRIVERS: &[&str] = &["openshell-driver-vm", "kata-clh", "docker", "podman"];
const VALID_DEFAULT_EGRESS: &[&str] = &["deny", "allow"];
const VALID_CREDENTIAL_MODES: &[&str] = &["proxy-inject", "disabled"];
const VALID_CREDENTIAL_SOURCES: &[&str] = &["system-keychain", "waddleai-proxy", "vault"];
const VALID_DISPLAY_BACKENDS: &[&str] = &["wayland", "x11", "headless"];
const VALID_GATEWAY_SCHEMES: &[&str] = &["http", "https", "grpc", "grpcs"];
const VALID_LANDLOCK_MODES: &[&str] = &["best_effort", "hard_requirement", "disabled"];
const FORBIDDEN_SECRET_FIELDS: &[&str] = &[
    "value",
    "secret",
    "api_key",
    "token",
    "password",
    "private_key",
];
const NESTED_SECTIONS: &[&str] = &[
    "compute",
    "landlock",
    "network",
    "credentials",
    "filesystem",
    "display",
    "safe_fetch",
    "sandbox_runtime",
];

const MAX_LIST_ITEMS: usize = 128;
const MAX_POLICY_YAML_BYTES: usize = 65_536;

/// Returns PenguinTech's base OpenShell configuration (Schema v2 / Policy Schema v1).
pub fn default_config(bundled_gateway_url: &str) -> Value {
    json!({
        "enabled": false,
        "gateway_url": bundled_gateway_url,
        "spiffe_id": DEFAULT_SPIFFE_ID,
        "policy_name": "penguintech-agent-default",
        "schema_version": 2,
        "policy_version": 1,
        "compute_driver": "vm",
        "allow_unauthenticated_users": false,
        "enable_bind_mounts": true,
        "allow_driver_config": true,
        "sandbox_uid": 1000,
        "sandbox_gid": 1000,
        "max_sandboxes_per_tenant": 16,
        "max_bind_mounts": MAX_BIND_MOUNTS,
        "sandbox_idle_timeout_seconds": 1800,
        "policy_prover_enabled": true,
        "enforce_waddleai_proxy": true,
        "client_bootstrap_enabled": true,
        "compute": {
            "driver": "openshell-driver-vm",
            "rootfs_immutable": true,
            "rootfs_ephemeral_overlay": true,
            "vcpus": 4,
            "memory_mib": 8192,
            "overlay_disk_gib": 20,
            "resource_admission_enabled": false,
        },
        "landlock": {
            "compatibility": "best_effort",
        },
        "network": {
            "default_egress": "deny",
            "audit_blocked": true,
            "deny_cidrs": [
                "169.254.169.254/32",
                "10.0.0.0/8",
                "172.16.0.0/12",
                "192.168.0.0/16",
            ],
            "allow_domains": [
                "*.penguintech.cloud",
                "*.penguincloud.io",
                "api.anthropic.com",
                "claude.ai",
                "claude.com",
                "console.anthropic.com",
                "platform.claude.com",
                "api.openai.com",
                "chatgpt.com",
                "auth.openai.com",
                "platform.openai.com",
                "generativelanguage.googleapis.com",
                "accounts.google.com",
                "oauth2.googleapis.com",
                "antigravity.google",
                "*.googleapis.com",
                "api.githubcopilot.com",
                "github.com",
                "api.github.com",
                "ghcr.io",
                "pypi.org",
                "files.pythonhosted.org",
                "registry.npmjs.org",
                "crates.io",
                "static.crates.io",
                "index.crates.io",
                "proxy.golang.org",
            ],
            "allow_local_proxies": [
                { "name": "ollama", "target": "127.0.0.1:11434" },
            ],
        },
        "credentials": {
            "mode": "proxy-inject",
            "allow_sandbox_env_secrets": false,
            "source": "system-keychain",
            "keychain_service": "penguintech-openshell",
            "keys": [
                {
                    "name": "ANTHROPIC_API_KEY",
                    "target_domain": "api.anthropic.com",
                    "header": "x-api-key",
                    "prefix": "",
                },
                {
                    "name": "OPENAI_API_KEY",
                    "target_domain": "api.openai.com",
                    "header": "Authorization",
                    "prefix": "Bearer ",
                },
                {
                    "name": "GEMINI_API_KEY",
                    "target_domain": "generativelanguage.googleapis.com",
                    "header": "x-goog-api-key",
                    "prefix": "",
                },
                {
                    "name": "GITHUB_TOKEN",
                    "target_domain": "api.github.com",
                    "header": "Authorization",
                    "prefix": "Bearer ",
                },
            ],
        },
        "filesystem": {
            "include_workdir": true,
            "workspace_rw": true,
            "read_only": [
                "/usr",
                "/lib",
                "/lib64",
                "/bin",
                "/sbin",
                "/etc/ssl",
                "/etc/resolv.conf",
            ],
            "read_write": [
                "/dev/ptmx",
                "/dev/pts",
                "/workspace/.git-common",
                "/sandbox",
                "/tmp",
            ],
            "deny_host_paths": [
                "~/.ssh",
                "~/.aws",
                "~/.kube",
                "~/.gnupg",
            ],
        },
        "display": {
            "enabled": false,
            "backend": "wayland",
            "wayland_display": "wayland-0",
            "x11_display": ":0",
            "xdg_runtime_dir": "/run/user/1000",
            "disable_dbus_keyring_when_headless": true,
        },
        "safe_fetch": {
            "enabled": true,
            "bind_addr": "127.0.0.1:18888",
            "max_response_bytes": 1_048_576,
            "block_private_ips": true,
            "sanitize_prompt_injection": true,
        },
        "sandbox_runtime": {
            "worktree_git_common_mount": true,
            "agents_dir_readonly": true,
            "vm_local_keyring": true,
            "strip_dbus_when_headless": true,
        },
        "allowed_binaries": [
            "/usr/bin/git",
            "/usr/bin/claude",
            "/usr/local/bin/claude.exe",
            "/usr/local/bin/codex",
            "/usr/local/bin/agy",
            "/usr/local/bin/opencode",
            "/usr/bin/curl",
            "/usr/bin/python3",
            "/usr/bin/node",
            "/usr/local/bin/cargo",
        ],
        "custom_policy_yaml": "",
    })
}

/// Deep-merges a partial configuration patch onto `base` without mutating either input.
pub fn merge_config(base: &Value, patch: &Value) -> Value {
    let mut merged = base.clone();
    let Some(base_map) = merged.as_object_mut() else {
        return merged;
    };
    let Some(patch_map) = patch.as_object() else {
        return merged;
    };

    for (key, value) in patch_map {
        if value.is_null() {
            continue;
        }
        if NESTED_SECTIONS.contains(&key.as_str()) {
            merge_nested_section(base_map, key, value);
        } else if base_map.contains_key(key) {
            base_map.insert(key.clone(), value.clone());
        }
    }
    merged
}

fn merge_nested_section(base_map: &mut Map<String, Value>, key: &str, value: &Value) {
    let (Some(Value::Object(dst)), Some(src)) = (base_map.get_mut(key), value.as_object()) else {
        return;
    };
    for (sub_key, sub_val) in src {
        if !sub_val.is_null() {
            dst.insert(sub_key.clone(), sub_val.clone());
        }
    }
}

/// Validates a complete OpenShell configuration document and returns an error string on violation.
pub fn validate_config(cfg: &Value) -> Result<(), String> {
    let gateway_url = cfg.get("gateway_url").and_then(Value::as_str).unwrap_or("");
    if !gateway_url.is_empty() {
        validate_gateway_url(gateway_url)?;
    }

    let spiffe_id = cfg.get("spiffe_id").and_then(Value::as_str).unwrap_or("");
    if !spiffe_id.is_empty() && !spiffe_id.starts_with("spiffe://") {
        return Err("spiffe_id must start with spiffe://".to_string());
    }

    validate_enum_field(cfg, "compute_driver", VALID_COMPUTE_DRIVERS)?;
    check_int_range(cfg, "max_sandboxes_per_tenant", 1, 1024)?;
    check_int_range(cfg, "max_bind_mounts", 0, MAX_BIND_MOUNTS)?;
    check_int_range(cfg, "sandbox_uid", 1, 65_534)?;
    check_int_range(cfg, "sandbox_gid", 1, 65_534)?;
    check_int_range(cfg, "sandbox_idle_timeout_seconds", 60, 86_400)?;

    let compute = cfg.get("compute").unwrap_or(&Value::Null);
    validate_enum_nested(compute, "driver", "compute.driver", VALID_POLICY_DRIVERS)?;
    check_nested_int_range(compute, "vcpus", "compute.vcpus", 1, 128)?;
    check_nested_int_range(compute, "memory_mib", "compute.memory_mib", 512, 524_288)?;
    check_nested_int_range(
        compute,
        "overlay_disk_gib",
        "compute.overlay_disk_gib",
        1,
        2048,
    )?;

    let landlock = cfg.get("landlock").unwrap_or(&Value::Null);
    validate_enum_nested(
        landlock,
        "compatibility",
        "landlock.compatibility",
        VALID_LANDLOCK_MODES,
    )?;

    validate_network(cfg.get("network").unwrap_or(&Value::Null))?;
    validate_credentials(cfg.get("credentials").unwrap_or(&Value::Null))?;
    validate_filesystem(cfg.get("filesystem").unwrap_or(&Value::Null))?;
    validate_display(cfg.get("display").unwrap_or(&Value::Null))?;
    validate_safe_fetch(cfg.get("safe_fetch").unwrap_or(&Value::Null))?;
    validate_allowed_binaries(cfg.get("allowed_binaries").unwrap_or(&Value::Null))?;

    let custom_yaml = cfg
        .get("custom_policy_yaml")
        .and_then(Value::as_str)
        .unwrap_or("");
    if custom_yaml.len() > MAX_POLICY_YAML_BYTES {
        return Err(format!(
            "custom_policy_yaml exceeds maximum size of {MAX_POLICY_YAML_BYTES} bytes"
        ));
    }
    Ok(())
}

fn validate_gateway_url(raw: &str) -> Result<(), String> {
    if raw.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err("gateway_url must not contain whitespace or control characters".to_string());
    }
    let Some((scheme, rest)) = raw.split_once("://") else {
        return Err("gateway_url must include scheme://host".to_string());
    };
    if !VALID_GATEWAY_SCHEMES.contains(&scheme) {
        return Err(format!(
            "gateway_url scheme must be one of: {}",
            VALID_GATEWAY_SCHEMES.join(", ")
        ));
    }
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    if authority.is_empty() {
        return Err("gateway_url must include a non-empty host".to_string());
    }
    if authority.contains('@') {
        return Err("gateway_url must not embed userinfo credentials".to_string());
    }
    Ok(())
}

fn validate_network(network: &Value) -> Result<(), String> {
    validate_enum_nested(
        network,
        "default_egress",
        "network.default_egress",
        VALID_DEFAULT_EGRESS,
    )?;

    if let Some(cidrs) = network.get("deny_cidrs").and_then(Value::as_array) {
        check_list_len("network.deny_cidrs", cidrs.len())?;
        for entry in cidrs {
            let s = entry
                .as_str()
                .ok_or_else(|| "network.deny_cidrs entries must be strings".to_string())?;
            validate_cidr(s)?;
        }
    }

    if let Some(domains) = network.get("allow_domains").and_then(Value::as_array) {
        check_list_len("network.allow_domains", domains.len())?;
        for entry in domains {
            let s = entry
                .as_str()
                .ok_or_else(|| "network.allow_domains entries must be strings".to_string())?;
            if !is_valid_domain(s) {
                return Err(format!("invalid domain in network.allow_domains: {s:?}"));
            }
        }
    }

    if let Some(proxies) = network.get("allow_local_proxies").and_then(Value::as_array) {
        check_list_len("network.allow_local_proxies", proxies.len())?;
        for entry in proxies {
            let obj = entry.as_object().ok_or_else(|| {
                "each network.allow_local_proxies entry must be an object".to_string()
            })?;
            let name = obj.get("name").and_then(Value::as_str).unwrap_or("");
            let target = obj.get("target").and_then(Value::as_str).unwrap_or("");
            if name.trim().is_empty() || !is_valid_host_port(target) {
                return Err(format!(
                    "invalid network.allow_local_proxies entry: name={name:?} target={target:?}"
                ));
            }
        }
    }
    Ok(())
}

fn validate_credentials(creds: &Value) -> Result<(), String> {
    validate_enum_nested(creds, "mode", "credentials.mode", VALID_CREDENTIAL_MODES)?;
    validate_enum_nested(
        creds,
        "source",
        "credentials.source",
        VALID_CREDENTIAL_SOURCES,
    )?;

    let Some(keys) = creds.get("keys").and_then(Value::as_array) else {
        return Ok(());
    };
    check_list_len("credentials.keys", keys.len())?;
    for entry in keys {
        let obj = entry
            .as_object()
            .ok_or_else(|| "each credentials.keys entry must be an object".to_string())?;
        for forbidden in FORBIDDEN_SECRET_FIELDS {
            if obj.contains_key(*forbidden) {
                return Err(format!(
                    "credentials.keys must only declare header bindings, \
                     never raw secret field {forbidden:?}"
                ));
            }
        }
        let name = obj.get("name").and_then(Value::as_str).unwrap_or("");
        let domain = obj
            .get("target_domain")
            .and_then(Value::as_str)
            .unwrap_or("");
        let header = obj.get("header").and_then(Value::as_str).unwrap_or("");
        if !is_valid_env_name(name) {
            return Err(format!("invalid credential key name: {name:?}"));
        }
        if !is_valid_domain(domain) {
            return Err(format!("invalid credential target_domain: {domain:?}"));
        }
        if !is_valid_header_name(header) {
            return Err(format!("invalid credential header: {header:?}"));
        }
    }
    Ok(())
}

fn validate_filesystem(fs: &Value) -> Result<(), String> {
    for list_key in ["read_only", "read_write"] {
        if let Some(items) = fs.get(list_key).and_then(Value::as_array) {
            let label = format!("filesystem.{list_key}");
            check_list_len(&label, items.len())?;
            for item in items {
                let p = item
                    .as_str()
                    .ok_or_else(|| format!("{label} entries must be strings"))?;
                if !is_valid_abs_path(p) {
                    return Err(format!(
                        "{label} entries must be normalized absolute paths (got {p:?})"
                    ));
                }
            }
        }
    }

    if let Some(deny) = fs.get("deny_host_paths").and_then(Value::as_array) {
        check_list_len("filesystem.deny_host_paths", deny.len())?;
        for item in deny {
            let p = item
                .as_str()
                .ok_or_else(|| "filesystem.deny_host_paths entries must be strings".to_string())?;
            if !is_valid_host_path(p) {
                return Err(format!(
                    "filesystem.deny_host_paths entries must be absolute or ~/ paths (got {p:?})"
                ));
            }
        }
    }
    Ok(())
}

fn validate_display(display: &Value) -> Result<(), String> {
    validate_enum_nested(
        display,
        "backend",
        "display.backend",
        VALID_DISPLAY_BACKENDS,
    )?;
    let xdg = display
        .get("xdg_runtime_dir")
        .and_then(Value::as_str)
        .unwrap_or("");
    if !xdg.is_empty() && !is_valid_abs_path(xdg) {
        return Err(format!(
            "display.xdg_runtime_dir must be an absolute path (got {xdg:?})"
        ));
    }
    Ok(())
}

fn validate_safe_fetch(sf: &Value) -> Result<(), String> {
    match sf.get("bind_addr").and_then(Value::as_str) {
        Some(bind_addr) if !is_valid_host_port(bind_addr) => {
            return Err(format!(
                "safe_fetch.bind_addr must be host:port (got {bind_addr:?})"
            ));
        }
        _ => {}
    }
    if sf.get("max_response_bytes").is_some() {
        check_nested_int_range(
            sf,
            "max_response_bytes",
            "safe_fetch.max_response_bytes",
            1024,
            10_485_760,
        )?;
    }
    Ok(())
}

fn validate_allowed_binaries(bins: &Value) -> Result<(), String> {
    let Some(items) = bins.as_array() else {
        return Ok(());
    };
    check_list_len("allowed_binaries", items.len())?;
    for item in items {
        let b = item
            .as_str()
            .ok_or_else(|| "allowed_binaries entries must be strings".to_string())?;
        if !is_valid_abs_path(b) {
            return Err(format!(
                "allowed_binaries entries must be absolute paths (got {b:?})"
            ));
        }
    }
    Ok(())
}

fn validate_enum_field(cfg: &Value, field: &str, allowed: &[&str]) -> Result<(), String> {
    validate_enum_nested(cfg, field, field, allowed)
}

fn validate_enum_nested(
    obj: &Value,
    field: &str,
    label: &str,
    allowed: &[&str],
) -> Result<(), String> {
    let val = obj.get(field).and_then(Value::as_str).unwrap_or("");
    if allowed.contains(&val) {
        Ok(())
    } else {
        Err(format!("{label} must be one of: {}", allowed.join(", ")))
    }
}

fn check_int_range(cfg: &Value, field: &str, low: i64, high: i64) -> Result<(), String> {
    check_nested_int_range(cfg, field, field, low, high)
}

fn check_nested_int_range(
    obj: &Value,
    field: &str,
    label: &str,
    low: i64,
    high: i64,
) -> Result<(), String> {
    let Some(val) = obj.get(field).and_then(Value::as_i64) else {
        return Err(format!(
            "{label} must be an integer between {low} and {high}"
        ));
    };
    if (low..=high).contains(&val) {
        Ok(())
    } else {
        Err(format!(
            "{label} must be an integer between {low} and {high}"
        ))
    }
}

fn check_list_len(label: &str, len: usize) -> Result<(), String> {
    if len <= MAX_LIST_ITEMS {
        Ok(())
    } else {
        Err(format!("{label} cannot exceed {MAX_LIST_ITEMS} entries"))
    }
}

fn validate_cidr(raw: &str) -> Result<(), String> {
    let Some((addr_str, prefix_str)) = raw.split_once('/') else {
        return Err(format!("invalid CIDR in network.deny_cidrs: {raw:?}"));
    };
    let addr: IpAddr = addr_str
        .parse()
        .map_err(|_| format!("invalid IP in network.deny_cidrs: {raw:?}"))?;
    let prefix: u8 = prefix_str
        .parse()
        .map_err(|_| format!("invalid prefix in network.deny_cidrs: {raw:?}"))?;
    let max_prefix = match addr {
        IpAddr::V4(_) => 32,
        IpAddr::V6(_) => 128,
    };
    if prefix > max_prefix {
        return Err(format!(
            "CIDR prefix out of range in network.deny_cidrs: {raw:?}"
        ));
    }
    Ok(())
}

fn is_valid_domain(dom: &str) -> bool {
    !dom.is_empty()
        && dom.len() <= 253
        && dom
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'*' | b'.' | b'-'))
}

fn is_valid_host_port(raw: &str) -> bool {
    let Some((host, port_str)) = raw.rsplit_once(':') else {
        return false;
    };
    match port_str.parse::<u16>() {
        Ok(p) if p > 0 => {}
        _ => return false,
    }
    !host.is_empty()
        && host.len() <= 253
        && host
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'[' | b']' | b':'))
}

fn is_valid_env_name(name: &str) -> bool {
    let mut chars = name.bytes();
    let Some(first) = chars.next() else {
        return false;
    };
    first.is_ascii_uppercase()
        && name.len() <= 128
        && chars.all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_')
}

fn is_valid_header_name(header: &str) -> bool {
    !header.is_empty()
        && header.len() <= 128
        && header
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-')
}

fn is_valid_abs_path(path: &str) -> bool {
    if !path.starts_with('/') || path.len() > 256 || path.contains("..") {
        return false;
    }
    path.bytes()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'/' | b'.' | b'_' | b'@' | b'+' | b'-'))
}

fn is_valid_host_path(path: &str) -> bool {
    if let Some(rest) = path.strip_prefix('~') {
        return is_valid_abs_path(rest);
    }
    is_valid_abs_path(path)
}

/// Loads the tenant's resolved OpenShell config row, merging stored overrides onto defaults.
pub fn load_tenant_config(host: &dyn ServiceHost) -> Result<(String, Value, String, i64), String> {
    let caller = host.caller();
    let rows = host.query_rows("openshell_configs", &[], 10)?;
    let defaults = default_config(DEFAULT_GATEWAY_URL);
    if let Some(row) = rows.first() {
        let public_id = row
            .get("public_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let stored_cfg = row.get("config_json").unwrap_or(&Value::Null);
        let merged = merge_config(&defaults, stored_cfg);
        let sha = row
            .get("policy_sha256")
            .and_then(Value::as_str)
            .map(ToOwned::to_owned)
            .unwrap_or_else(|| sha256_hex(&render_agent_policy_yaml(&merged)));
        let updated_at_ms = row
            .get("updated_at_ms")
            .and_then(Value::as_i64)
            .unwrap_or_else(|| host.now_unix_ms());
        return Ok((public_id, merged, sha, updated_at_ms));
    }

    let now_ms = host.now_unix_ms();
    let public_id = next_public_id(caller.tenant_public_id, "openshell_config", now_ms).to_string();
    let sha = sha256_hex(&render_agent_policy_yaml(&defaults));
    Ok((public_id, defaults, sha, now_ms))
}

/// Handler for `openshell:config_get`.
pub fn config_get(host: &dyn ServiceHost) -> Result<Value, String> {
    let (public_id, config, policy_sha256, updated_at_ms) = load_tenant_config(host)?;
    Ok(json!({
        "public_id": public_id,
        "config": config,
        "policy_sha256": policy_sha256,
        "updated_at_ms": updated_at_ms,
    }))
}

/// Handler for `openshell:config_update`.
pub fn config_update(host: &dyn ServiceHost, args: Value) -> Result<Value, String> {
    let patch = args
        .get("patch")
        .filter(|v| v.is_object())
        .ok_or_else(|| "patch must be a JSON object".to_string())?;
    let (public_id, current, _, _) = load_tenant_config(host)?;
    let merged = merge_config(&current, patch);
    validate_config(&merged)?;

    let policy_yaml = render_agent_policy_yaml(&merged);
    let lint = lint_policy(&policy_yaml);
    if !lint.get("valid").and_then(Value::as_bool).unwrap_or(false) {
        let errs = lint
            .get("errors")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(Value::as_str)
                    .collect::<Vec<_>>()
                    .join("; ")
            })
            .unwrap_or_else(|| "unknown policy lint error".to_string());
        return Err(format!("policy lint failed: {errs}"));
    }

    persist_config_and_revision(host, &public_id, &merged, &policy_yaml)
}

/// Handler for `openshell:config_reset`.
pub fn config_reset(host: &dyn ServiceHost) -> Result<Value, String> {
    let (public_id, _, _, _) = load_tenant_config(host)?;
    let defaults = default_config(DEFAULT_GATEWAY_URL);
    let policy_yaml = render_agent_policy_yaml(&defaults);
    persist_config_and_revision(host, &public_id, &defaults, &policy_yaml)
}

fn persist_config_and_revision(
    host: &dyn ServiceHost,
    config_public_id: &str,
    cfg: &Value,
    policy_yaml: &str,
) -> Result<Value, String> {
    let caller = host.caller();
    let now_ms = host.now_unix_ms();
    let gateway_toml = render_gateway_toml(cfg);
    let gateway_toml_sha256 = sha256_hex(&gateway_toml);
    let policy_sha256 = sha256_hex(policy_yaml);

    let driver_code = cfg
        .get("compute_driver")
        .and_then(Value::as_str)
        .and_then(|s| ComputeDriverCode::from_label(s).ok())
        .unwrap_or(ComputeDriverCode::Vm)
        .as_i16();
    let landlock_code = cfg
        .get("landlock")
        .and_then(|l| l.get("compatibility"))
        .and_then(Value::as_str)
        .and_then(|s| LandlockCompatCode::from_label(s).ok())
        .unwrap_or(LandlockCompatCode::BestEffort)
        .as_i16();

    let cfg_row = json!({
        "public_id": config_public_id,
        "tenant_public_id": caller.tenant_public_id,
        "team_public_id": caller.team_public_id,
        "schema_version": cfg.get("schema_version").and_then(Value::as_i64).unwrap_or(2),
        "policy_version": cfg.get("policy_version").and_then(Value::as_i64).unwrap_or(1),
        "compute_driver_code": driver_code,
        "landlock_compat_code": landlock_code,
        "config_json": cfg,
        "policy_sha256": policy_sha256,
        "created_at_ms": now_ms,
        "updated_at_ms": now_ms,
    });
    host.upsert_row("openshell_configs", &cfg_row)?;

    let rev_id = next_public_id(caller.tenant_public_id, "openshell_revision", now_ms);
    let rev_row = json!({
        "public_id": rev_id,
        "tenant_public_id": caller.tenant_public_id,
        "config_public_id": config_public_id,
        "actor_public_id": caller.actor_public_id,
        "schema_version": 2,
        "policy_version": 1,
        "policy_sha256": policy_sha256,
        "gateway_toml_sha256": gateway_toml_sha256,
        "gateway_toml": gateway_toml,
        "agent_policy_yaml": policy_yaml,
        "created_at_ms": now_ms,
    });
    host.upsert_row("openshell_policy_revisions", &rev_row)?;
    host.kv_set("policy_sha256", &policy_sha256, Some(3600))?;

    Ok(json!({
        "public_id": config_public_id,
        "config": cfg,
        "gateway_toml": gateway_toml,
        "agent_policy_yaml": policy_yaml,
        "policy_sha256": policy_sha256,
        "updated_at_ms": now_ms,
    }))
}

/// Handler for `openshell:client_profile`.
pub fn client_profile(host: &dyn ServiceHost) -> Result<Value, String> {
    let (public_id, cfg, _, _) = load_tenant_config(host)?;
    let gateway_toml = render_gateway_toml(&cfg);
    let agent_policy_yaml = render_agent_policy_yaml(&cfg);
    let policy_sha256 = sha256_hex(&agent_policy_yaml);

    Ok(json!({
        "public_id": public_id,
        "enabled": cfg.get("enabled").and_then(Value::as_bool).unwrap_or(false),
        "gateway_url": cfg
            .get("gateway_url")
            .and_then(Value::as_str)
            .unwrap_or(DEFAULT_GATEWAY_URL),
        "spiffe_id": cfg
            .get("spiffe_id")
            .and_then(Value::as_str)
            .unwrap_or(DEFAULT_SPIFFE_ID),
        "policy_name": cfg
            .get("policy_name")
            .and_then(Value::as_str)
            .unwrap_or("penguintech-agent-default"),
        "compute_driver": cfg
            .get("compute_driver")
            .and_then(Value::as_str)
            .unwrap_or("vm"),
        "enforce_waddleai_proxy": cfg
            .get("enforce_waddleai_proxy")
            .and_then(Value::as_bool)
            .unwrap_or(true),
        "compute": cfg.get("compute").cloned().unwrap_or(Value::Null),
        "landlock": cfg.get("landlock").cloned().unwrap_or(Value::Null),
        "network": cfg.get("network").cloned().unwrap_or(Value::Null),
        "credentials": cfg.get("credentials").cloned().unwrap_or(Value::Null),
        "filesystem": cfg.get("filesystem").cloned().unwrap_or(Value::Null),
        "display": cfg.get("display").cloned().unwrap_or(Value::Null),
        "safe_fetch": cfg.get("safe_fetch").cloned().unwrap_or(Value::Null),
        "sandbox_runtime": cfg.get("sandbox_runtime").cloned().unwrap_or(Value::Null),
        "allowed_binaries": cfg.get("allowed_binaries").cloned().unwrap_or_else(|| json!([])),
        "gateway_toml": gateway_toml,
        "agent_policy_yaml": agent_policy_yaml,
        "policy_sha256": policy_sha256,
    }))
}
