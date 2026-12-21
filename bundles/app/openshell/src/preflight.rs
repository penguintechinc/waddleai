//! Sandbox preflight workflow (`sandbox.preflight`).
//! Checks feature flag, agent kind, tenant quota, 3-mount cap, VM-local keyring plan,
//! and Ubuntu 26.04 LTS display/headless D-Bus environment variables.

use crate::runtime::{call_openshell_tool, AppRuntime};
use serde_json::{json, Value};

/// PostHog feature flag gating the OpenShell app bundle workflows.
pub const FLAG_OPENSHELL_APP: &str = "waddleai.app.openshell";
/// Supported agent CLI harnesses for preflight and bootstrap workflows.
pub const VALID_AGENTS: &[&str] = &["claude", "codex", "agy", "opencode"];
const HARD_MAX_BIND_MOUNTS: usize = 3;

/// Validates whether a requested agent sandbox may start under current tenant config and quota.
pub fn run_preflight(rt: &dyn AppRuntime, input: Value) -> Result<Value, String> {
    if !rt.get_flag(FLAG_OPENSHELL_APP) {
        rt.metric_inc(
            "openshell_app_preflight_denied_total",
            1,
            &json!({ "reason": "feature_flag_disabled" }),
        );
        return Ok(json!({
            "allowed": false,
            "handled": false,
            "reason": "feature_flag_disabled",
            "flag": FLAG_OPENSHELL_APP,
        }));
    }

    let agent = normalize_agent(input.get("agent").and_then(Value::as_str).unwrap_or(""))?;
    let is_worktree = input
        .get("is_worktree")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let has_agents_dir = input
        .get("has_agents_dir")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let extra_mount = input
        .get("extra_mount")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty());

    let cfg_res = call_openshell_tool(rt, "openshell:config_get", &json!({}))?;
    let cfg = cfg_res.get("config").unwrap_or(&cfg_res);
    let list_res = call_openshell_tool(rt, "openshell:sandbox_list", &json!({}))?;

    let enabled = cfg.get("enabled").and_then(Value::as_bool).unwrap_or(false);
    let active_count = list_res
        .get("active_count")
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let max_sandboxes = list_res
        .get("max_sandboxes_per_tenant")
        .or_else(|| cfg.get("max_sandboxes_per_tenant"))
        .and_then(Value::as_u64)
        .unwrap_or(16);

    if !enabled {
        rt.metric_inc(
            "openshell_app_preflight_denied_total",
            1,
            &json!({ "reason": "openshell_disabled" }),
        );
        return Ok(json!({
            "allowed": false,
            "handled": true,
            "agent": agent,
            "reason": "openshell_disabled",
            "active_count": active_count,
            "max_sandboxes_per_tenant": max_sandboxes,
        }));
    }

    if active_count >= max_sandboxes {
        rt.metric_inc(
            "openshell_app_preflight_denied_total",
            1,
            &json!({ "reason": "quota_exceeded" }),
        );
        return Ok(json!({
            "allowed": false,
            "handled": true,
            "agent": agent,
            "reason": "quota_exceeded",
            "active_count": active_count,
            "max_sandboxes_per_tenant": max_sandboxes,
        }));
    }

    let max_mounts = cfg
        .get("max_bind_mounts")
        .and_then(Value::as_u64)
        .unwrap_or(HARD_MAX_BIND_MOUNTS as u64)
        .min(HARD_MAX_BIND_MOUNTS as u64) as usize;
    let mounts = build_mount_plan(is_worktree, has_agents_dir, extra_mount, max_mounts);
    let keyring_plan = build_keyring_plan(cfg);
    let display_env = build_display_env_plan(cfg);

    rt.metric_inc(
        "openshell_app_preflight_allowed_total",
        1,
        &json!({ "agent": agent }),
    );
    rt.log(
        "info",
        "openshell preflight passed",
        &json!({ "agent": agent, "mount_count": mounts.len(), "now_unix_ms": rt.now_unix_ms() }),
    );

    Ok(json!({
        "allowed": true,
        "handled": true,
        "agent": agent,
        "active_count": active_count,
        "max_sandboxes_per_tenant": max_sandboxes,
        "mounts": mounts,
        "mount_count": mounts.len(),
        "max_bind_mounts": max_mounts,
        "keyring_plan": keyring_plan,
        "display_env": display_env,
    }))
}

/// Validates and lowercases an agent identifier (`claude`, `codex`, `agy`, or `opencode`).
pub fn normalize_agent(raw: &str) -> Result<String, String> {
    let lower = raw.trim().to_ascii_lowercase();
    if VALID_AGENTS.contains(&lower.as_str()) {
        Ok(lower)
    } else {
        Err(format!(
            "unsupported agent {raw:?}; expected one of: {}",
            VALID_AGENTS.join(", ")
        ))
    }
}

fn build_mount_plan(
    is_worktree: bool,
    has_agents_dir: bool,
    extra_mount: Option<&str>,
    max_mounts: usize,
) -> Vec<Value> {
    let mut mounts: Vec<Value> = Vec::new();
    if max_mounts == 0 {
        return mounts;
    }

    mounts.push(json!({
        "target": "/workspace",
        "mode": "rw",
        "purpose": "workdir",
    }));

    if mounts.len() < max_mounts && is_worktree {
        mounts.push(json!({
            "target": "/workspace/.git-common",
            "mode": "rw",
            "purpose": "worktree_git_common",
        }));
    } else if mounts.len() < max_mounts && has_agents_dir {
        mounts.push(json!({
            "target": "/workspace/.agents",
            "mode": "ro",
            "purpose": "agents_readonly",
        }));
    }

    if mounts.len() < max_mounts {
        if let Some(extra) = extra_mount {
            mounts.push(json!({
                "target": extra,
                "mode": "ro",
                "purpose": "extra",
            }));
        } else {
            mounts.push(json!({
                "target": "/sandbox",
                "mode": "rw",
                "purpose": "scratch",
            }));
        }
    }

    mounts
}

fn build_keyring_plan(cfg: &Value) -> Value {
    let creds = cfg.get("credentials").unwrap_or(&Value::Null);
    let runtime = cfg.get("sandbox_runtime").unwrap_or(&Value::Null);
    let vm_local = runtime
        .get("vm_local_keyring")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let credential_mode = creds
        .get("mode")
        .and_then(Value::as_str)
        .unwrap_or("proxy-inject");
    let keychain_service = creds
        .get("keychain_service")
        .and_then(Value::as_str)
        .unwrap_or("penguintech-openshell");

    json!({
        "mode": if vm_local { "vm-local" } else { "disabled" },
        "host_keyring_exposed": false,
        "credential_mode": credential_mode,
        "keychain_service": keychain_service,
    })
}

/// Computes Ubuntu 26.04 LTS display and headless D-Bus environment adjustments.
pub fn build_display_env_plan(cfg: &Value) -> Value {
    let display = cfg.get("display").unwrap_or(&Value::Null);
    let enabled = display
        .get("enabled")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let backend = display
        .get("backend")
        .and_then(Value::as_str)
        .unwrap_or("wayland");
    let wayland_display = display
        .get("wayland_display")
        .and_then(Value::as_str)
        .unwrap_or("wayland-0");
    let x11_display = display
        .get("x11_display")
        .and_then(Value::as_str)
        .unwrap_or(":0");
    let xdg_runtime_dir = display
        .get("xdg_runtime_dir")
        .and_then(Value::as_str)
        .unwrap_or("/run/user/1000");
    let disable_dbus_when_headless = display
        .get("disable_dbus_keyring_when_headless")
        .and_then(Value::as_bool)
        .unwrap_or(true);

    let headless = !enabled || backend == "headless";
    if headless {
        let env_unset = if disable_dbus_when_headless {
            vec!["DBUS_SESSION_BUS_ADDRESS"]
        } else {
            Vec::new()
        };
        return json!({
            "profile": "ubuntu-26.04-lts",
            "headless": true,
            "backend": backend,
            "env_set": {},
            "env_unset": env_unset,
        });
    }

    let env_set = if backend == "x11" {
        json!({
            "DISPLAY": x11_display,
            "XDG_RUNTIME_DIR": xdg_runtime_dir,
        })
    } else {
        json!({
            "WAYLAND_DISPLAY": wayland_display,
            "DISPLAY": x11_display,
            "XDG_RUNTIME_DIR": xdg_runtime_dir,
        })
    };

    json!({
        "profile": "ubuntu-26.04-lts",
        "headless": false,
        "backend": backend,
        "env_set": env_set,
        "env_unset": [],
    })
}
