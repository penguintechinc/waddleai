//! Penguin Foundation D21 `kind: app` WASM bundle for OpenShell (`openshell-app`).
//!
//! Orchestrates OpenShell workflows ("the what, why, and when") strictly through
//! `tool.call:openshell:*` (`penguin:tool`) and `penguin:core` — zero raw DB, zero
//! network, zero host filesystem, zero PII.

pub mod audit;
pub mod bootstrap;
pub mod preflight;
pub mod reconcile;
pub mod runtime;

use runtime::AppRuntime;

/// Entrypoint for `sandbox.preflight`.
pub fn sandbox_preflight(rt: &dyn AppRuntime, input_json: &str) -> Result<String, String> {
    let input = serde_json::from_str(input_json).map_err(|e| format!("invalid input_json: {e}"))?;
    let val = preflight::run_preflight(rt, input)?;
    serde_json::to_string(&val).map_err(|e| e.to_string())
}

/// Entrypoint for `policy.reconcile`.
pub fn policy_reconcile(rt: &dyn AppRuntime, input_json: &str) -> Result<String, String> {
    let input = serde_json::from_str(input_json).map_err(|e| format!("invalid input_json: {e}"))?;
    let val = reconcile::run_reconcile(rt, input)?;
    serde_json::to_string(&val).map_err(|e| e.to_string())
}

/// Entrypoint for `client.bootstrap_plan`.
pub fn client_bootstrap_plan(rt: &dyn AppRuntime, input_json: &str) -> Result<String, String> {
    let input = serde_json::from_str(input_json).map_err(|e| format!("invalid input_json: {e}"))?;
    let val = bootstrap::run_bootstrap_plan(rt, input)?;
    serde_json::to_string(&val).map_err(|e| e.to_string())
}

/// Entrypoint for `egress.audit_evaluate`.
pub fn egress_audit_evaluate(rt: &dyn AppRuntime, input_json: &str) -> Result<String, String> {
    let input = serde_json::from_str(input_json).map_err(|e| format!("invalid input_json: {e}"))?;
    let val = audit::run_egress_audit(rt, input)?;
    serde_json::to_string(&val).map_err(|e| e.to_string())
}

#[cfg(target_arch = "wasm32")]
mod wasm_component {
    use crate::runtime::AppRuntime;
    use serde_json::Value;

    wit_bindgen::generate!({
        world: "openshell-app",
        path: "../../../wit/penguin-openshell/v1/app.wit",
    });

    struct WitAppRuntime;

    impl AppRuntime for WitAppRuntime {
        fn call_tool(&self, tool_name: &str, args_json: &str) -> Result<String, String> {
            penguin::openshell_app::tool::call_tool(tool_name, args_json)
        }

        fn now_unix_ms(&self) -> i64 {
            penguin::openshell_app::core::now_unix_ms()
        }

        fn log(&self, level: &str, message: &str, fields: &Value) {
            let fields_json = serde_json::to_string(fields).unwrap_or_else(|_| "{}".to_string());
            penguin::openshell_app::core::log(level, message, &fields_json);
        }

        fn metric_inc(&self, name: &str, value: u64, labels: &Value) {
            let labels_json = serde_json::to_string(labels).unwrap_or_else(|_| "{}".to_string());
            penguin::openshell_app::core::metric_inc(name, value, &labels_json);
        }

        fn get_flag(&self, flag_key: &str) -> bool {
            penguin::openshell_app::core::get_flag(flag_key)
        }
    }

    struct OpenShellAppComponent;

    impl exports::penguin::openshell_app::workflow::Guest for OpenShellAppComponent {
        fn sandbox_preflight(input_json: String) -> Result<String, String> {
            let rt = WitAppRuntime;
            super::sandbox_preflight(&rt, &input_json)
        }

        fn policy_reconcile(input_json: String) -> Result<String, String> {
            let rt = WitAppRuntime;
            super::policy_reconcile(&rt, &input_json)
        }

        fn client_bootstrap_plan(input_json: String) -> Result<String, String> {
            let rt = WitAppRuntime;
            super::client_bootstrap_plan(&rt, &input_json)
        }

        fn egress_audit_evaluate(input_json: String) -> Result<String, String> {
            let rt = WitAppRuntime;
            super::egress_audit_evaluate(&rt, &input_json)
        }
    }

    export!(OpenShellAppComponent);
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::runtime::{call_openshell_tool, MockAppRuntime};
    use serde_json::{json, Value};

    fn parse(res: Result<String, String>) -> Value {
        let raw = res.expect("workflow hook should succeed");
        serde_json::from_str(&raw).expect("valid JSON output")
    }

    #[test]
    fn runtime_blocks_non_openshell_tools() {
        let rt = MockAppRuntime::new(1_700_000_000_000);
        assert!(call_openshell_tool(&rt, "aa:memory_recall", &json!({})).is_err());
    }

    #[test]
    fn preflight_fails_closed_when_flag_off_and_builds_3_mount_plan_when_on() {
        let mut rt = MockAppRuntime::new(1_700_000_000_000);
        rt.set_flag("waddleai.app.openshell", false);
        let disabled = parse(sandbox_preflight(
            &rt,
            &json!({ "agent": "claude" }).to_string(),
        ));
        assert_eq!(disabled["allowed"], false);
        assert_eq!(disabled["reason"], "feature_flag_disabled");

        rt.set_flag("waddleai.app.openshell", true);
        rt.push_response(
            "openshell:config_get",
            Ok(json!({
                "config": {
                    "enabled": true,
                    "max_sandboxes_per_tenant": 4,
                    "max_bind_mounts": 3,
                    "credentials": {
                        "mode": "proxy-inject",
                        "keychain_service": "penguintech-openshell",
                    },
                    "sandbox_runtime": { "vm_local_keyring": true },
                    "display": {
                        "enabled": false,
                        "backend": "wayland",
                        "wayland_display": "wayland-0",
                        "x11_display": ":0",
                        "xdg_runtime_dir": "/run/user/1000",
                        "disable_dbus_keyring_when_headless": true
                    }
                }
            })),
        );
        rt.push_response(
            "openshell:sandbox_list",
            Ok(json!({ "active_count": 1, "max_sandboxes_per_tenant": 4 })),
        );

        let ok = parse(sandbox_preflight(
            &rt,
            &json!({
                "agent": "opencode",
                "is_worktree": true,
                "has_agents_dir": true
            })
            .to_string(),
        ));
        assert_eq!(ok["allowed"], true);
        assert_eq!(ok["mount_count"], 3);
        assert_eq!(ok["mounts"][1]["target"], "/workspace/.git-common");
        assert_eq!(ok["keyring_plan"]["host_keyring_exposed"], false);
        assert_eq!(
            ok["display_env"]["env_unset"][0],
            "DBUS_SESSION_BUS_ADDRESS"
        );

        // Quota exceeded path
        rt.push_response(
            "openshell:config_get",
            Ok(json!({ "config": { "enabled": true, "max_sandboxes_per_tenant": 2 } })),
        );
        rt.push_response(
            "openshell:sandbox_list",
            Ok(json!({ "active_count": 2, "max_sandboxes_per_tenant": 2 })),
        );
        let full = parse(sandbox_preflight(
            &rt,
            &json!({ "agent": "codex" }).to_string(),
        ));
        assert_eq!(full["allowed"], false);
        assert_eq!(full["reason"], "quota_exceeded");

        // Invalid agent fails loud
        assert!(sandbox_preflight(&rt, &json!({ "agent": "unknown" }).to_string()).is_err());
    }

    #[test]
    fn reconcile_lints_before_update_and_aborts_on_lint_error() {
        let rt = MockAppRuntime::new(1_700_000_000_000);
        rt.push_response(
            "openshell:policy_lint",
            Ok(json!({ "valid": false, "errors": ["top-level name forbidden"] })),
        );
        let failed = policy_reconcile(
            &rt,
            &json!({ "policy_yaml": "version: 1\nname: bad\n" }).to_string(),
        );
        assert!(failed.is_err());
        let calls_after_fail = rt.recorded_calls();
        assert_eq!(calls_after_fail.len(), 1);
        assert_eq!(calls_after_fail[0].tool_name, "openshell:policy_lint");

        rt.push_response(
            "openshell:policy_lint",
            Ok(json!({ "valid": true, "errors": [] })),
        );
        rt.push_response(
            "openshell:config_update",
            Ok(json!({ "policy_sha256": "deadbeef" })),
        );
        let ok = parse(policy_reconcile(
            &rt,
            &json!({ "patch": { "enabled": true } }).to_string(),
        ));
        assert_eq!(ok["applied"], true);
        let calls = rt.recorded_calls();
        assert_eq!(calls.len(), 3);
        assert_eq!(calls[1].tool_name, "openshell:policy_lint");
        assert_eq!(calls[2].tool_name, "openshell:config_update");
    }

    #[test]
    fn bootstrap_plan_builds_non_secret_penguind_command() {
        let rt = MockAppRuntime::new(1_700_000_000_000);
        rt.push_response(
            "openshell:client_profile",
            Ok(json!({
                "enabled": true,
                "gateway_url": "grpcs://openshell.internal:17670",
                "spiffe_id": "spiffe://penguintech.io/alpha/waddleai-openshell",
                "compute_driver": "vm",
                "policy_name": "penguintech-agent-default",
                "policy_sha256": "abcd1234",
                "credentials": { "mode": "proxy-inject" },
                "display": {
                    "enabled": true,
                    "backend": "wayland",
                    "wayland_display": "wayland-0",
                    "x11_display": ":0",
                    "xdg_runtime_dir": "/run/user/1000",
                    "disable_dbus_keyring_when_headless": true
                },
                "gateway_toml": "[openshell]\nversion = 2\n",
                "agent_policy_yaml": "version: 1\n"
            })),
        );

        let plan = parse(client_bootstrap_plan(
            &rt,
            &json!({ "agent": "agy" }).to_string(),
        ));
        assert_eq!(plan["command"], "penguind");
        assert_eq!(plan["args"], json!(["waddleai", "sandbox", "--agy"]));
        assert_eq!(plan["contains_secrets"], false);
        assert_eq!(plan["env_set"]["WAYLAND_DISPLAY"], "wayland-0");
        assert!(rt
            .recorded_calls()
            .iter()
            .all(|c| c.tool_name.starts_with("openshell:")));
    }

    #[test]
    fn egress_audit_handles_allow_direct_safe_fetch_and_deny() {
        let rt = MockAppRuntime::new(1_700_000_000_000);
        let cfg = json!({
            "config": {
                "network": { "allow_domains": ["*.penguintech.cloud", "api.anthropic.com"] },
                "safe_fetch": { "enabled": true }
            }
        });

        rt.push_response("openshell:config_get", Ok(cfg.clone()));
        let direct = parse(egress_audit_evaluate(
            &rt,
            &json!({ "url": "https://api.penguintech.cloud/v1/health" }).to_string(),
        ));
        assert_eq!(direct["allowed"], true);
        assert_eq!(direct["verdict"], "allow_direct");

        rt.push_response("openshell:config_get", Ok(cfg.clone()));
        rt.push_response(
            "openshell:safe_fetch_check",
            Ok(json!({
                "allowed": true,
                "verdict_code": 2,
                "verdict": "allow_safe_fetch",
                "reason": "clean",
                "sanitized_content": "hello",
                "findings": []
            })),
        );
        let barrier = parse(egress_audit_evaluate(
            &rt,
            &json!({
                "url": "https://docs.example.org/spec",
                "content": "hello",
                "use_safe_fetch": true
            })
            .to_string(),
        ));
        assert_eq!(barrier["allowed"], true);
        assert_eq!(barrier["barrier"], "safe_fetch");
        assert_eq!(barrier["verdict"], "allow_safe_fetch");

        rt.push_response("openshell:config_get", Ok(cfg));
        let denied = parse(egress_audit_evaluate(
            &rt,
            &json!({
                "url": "https://evilpenguintech.cloud/exfil",
                "use_safe_fetch": false
            })
            .to_string(),
        ));
        assert_eq!(denied["allowed"], false);
        assert_eq!(denied["verdict"], "deny_policy");
        assert_eq!(denied["barrier"], "policy_deny");
    }

    #[test]
    fn preflight_covers_disabled_mounts_x11_and_headless_options() {
        let rt = MockAppRuntime::new(1_700_000_000_000);
        rt.push_response(
            "openshell:config_get",
            Ok(json!({ "config": { "enabled": false, "max_sandboxes_per_tenant": 4 } })),
        );
        rt.push_response(
            "openshell:sandbox_list",
            Ok(json!({ "active_count": 0, "max_sandboxes_per_tenant": 4 })),
        );
        let disabled = parse(sandbox_preflight(
            &rt,
            &json!({ "agent": "claude" }).to_string(),
        ));
        assert_eq!(disabled["allowed"], false);
        assert_eq!(disabled["reason"], "openshell_disabled");

        rt.push_response(
            "openshell:config_get",
            Ok(json!({
                "config": {
                    "enabled": true,
                    "max_bind_mounts": 0,
                    "sandbox_runtime": { "vm_local_keyring": false },
                    "display": {
                        "enabled": false,
                        "backend": "wayland",
                        "disable_dbus_keyring_when_headless": false,
                    },
                }
            })),
        );
        rt.push_response(
            "openshell:sandbox_list",
            Ok(json!({ "active_count": 0, "max_sandboxes_per_tenant": 4 })),
        );
        let zero_mounts = parse(sandbox_preflight(
            &rt,
            &json!({ "agent": "claude" }).to_string(),
        ));
        assert_eq!(zero_mounts["mount_count"], 0);
        assert_eq!(zero_mounts["keyring_plan"]["mode"], "disabled");
        assert_eq!(zero_mounts["display_env"]["env_unset"], json!([]));

        rt.push_response(
            "openshell:config_get",
            Ok(json!({
                "config": {
                    "enabled": true,
                    "max_bind_mounts": 3,
                    "display": {
                        "enabled": true,
                        "backend": "x11",
                        "x11_display": ":1",
                        "xdg_runtime_dir": "/run/user/1000",
                    },
                }
            })),
        );
        rt.push_response(
            "openshell:sandbox_list",
            Ok(json!({ "active_count": 0, "max_sandboxes_per_tenant": 4 })),
        );
        let x11 = parse(sandbox_preflight(
            &rt,
            &json!({
                "agent": "agy",
                "is_worktree": false,
                "has_agents_dir": true,
                "extra_mount": "/data",
            })
            .to_string(),
        ));
        assert_eq!(x11["mount_count"], 3);
        assert_eq!(x11["mounts"][1]["target"], "/workspace/.agents");
        assert_eq!(x11["mounts"][1]["mode"], "ro");
        assert_eq!(x11["mounts"][2]["target"], "/data");
        assert_eq!(x11["display_env"]["env_set"]["DISPLAY"], ":1");
        assert!(x11["display_env"]["env_set"]
            .get("WAYLAND_DISPLAY")
            .is_none());

        rt.push_response(
            "openshell:config_get",
            Ok(json!({
                "config": {
                    "enabled": true,
                    "display": { "enabled": true, "backend": "headless" },
                }
            })),
        );
        rt.push_response(
            "openshell:sandbox_list",
            Ok(json!({ "active_count": 0, "max_sandboxes_per_tenant": 4 })),
        );
        let headless = parse(sandbox_preflight(
            &rt,
            &json!({ "agent": "codex" }).to_string(),
        ));
        assert_eq!(headless["display_env"]["headless"], true);
    }

    #[test]
    fn reconcile_and_bootstrap_cover_flag_off_and_error_paths() {
        let mut flag_off = MockAppRuntime::new(1_700_000_000_000);
        flag_off.set_flag("waddleai.app.openshell", false);
        assert!(policy_reconcile(&flag_off, "{}").is_err());
        assert!(
            client_bootstrap_plan(&flag_off, &json!({ "agent": "claude" }).to_string()).is_err()
        );

        let rt = MockAppRuntime::new(1_700_000_000_000);
        rt.push_response(
            "openshell:policy_lint",
            Ok(json!({ "valid": true, "errors": [] })),
        );
        rt.push_response(
            "openshell:config_update",
            Ok(json!({ "policy_sha256": "abc" })),
        );
        let from_patch = parse(policy_reconcile(
            &rt,
            &json!({ "patch": { "custom_policy_yaml": "version: 1\n" } }).to_string(),
        ));
        assert_eq!(from_patch["applied"], true);

        rt.push_response(
            "openshell:policy_lint",
            Ok(json!({ "valid": true, "errors": [] })),
        );
        rt.push_response(
            "openshell:config_update",
            Ok(json!({ "policy_sha256": "def" })),
        );
        let from_yaml = parse(policy_reconcile(
            &rt,
            &json!({ "policy_yaml": "version: 1\n" }).to_string(),
        ));
        assert_eq!(from_yaml["applied"], true);
        let calls = rt.recorded_calls();
        assert_eq!(calls[3].args["patch"]["custom_policy_yaml"], "version: 1\n");

        assert!(client_bootstrap_plan(&rt, &json!({ "agent": "bogus" }).to_string()).is_err());

        rt.push_response("openshell:client_profile", Ok(json!({ "enabled": false })));
        assert!(client_bootstrap_plan(&rt, &json!({ "agent": "claude" }).to_string()).is_err());

        rt.push_response(
            "openshell:client_profile",
            Ok(json!({ "enabled": true, "gateway_url": "", "spiffe_id": "spiffe://x" })),
        );
        assert!(client_bootstrap_plan(&rt, &json!({ "agent": "claude" }).to_string()).is_err());

        rt.push_response(
            "openshell:client_profile",
            Ok(json!({
                "enabled": true,
                "gateway_url": "grpcs://gw:17670",
                "spiffe_id": "https://bad",
            })),
        );
        assert!(client_bootstrap_plan(&rt, &json!({ "agent": "claude" }).to_string()).is_err());
    }

    #[test]
    fn egress_audit_runtime_and_entrypoints_cover_edge_paths() {
        let mut flag_off = MockAppRuntime::new(1_700_000_000_000);
        flag_off.set_flag("waddleai.app.openshell", false);
        assert!(
            egress_audit_evaluate(&flag_off, &json!({ "url": "https://a.com" }).to_string())
                .is_err()
        );

        let rt = MockAppRuntime::new(1_700_000_000_000);
        for bad_input in [
            json!({}),
            json!({ "url": "   " }),
            json!({ "url": "ftp://x" }),
            json!({ "url": "no-scheme" }),
            json!({ "url": "https:///empty" }),
            json!({ "url": "https://u:p@host" }),
            json!({ "url": "http://[::1" }),
            json!({ "url": "http://:80/" }),
        ] {
            assert!(
                egress_audit_evaluate(&rt, &bad_input.to_string()).is_err(),
                "expected error for {bad_input}"
            );
        }

        let cfg = json!({
            "config": {
                "network": { "allow_domains": ["::1", "api.anthropic.com"] },
                "safe_fetch": { "enabled": true },
            }
        });
        rt.push_response("openshell:config_get", Ok(cfg.clone()));
        let ipv6_allow = parse(egress_audit_evaluate(
            &rt,
            &json!({ "url": "http://[::1]/" }).to_string(),
        ));
        assert_eq!(ipv6_allow["verdict"], "allow_direct");

        rt.push_response("openshell:config_get", Ok(cfg.clone()));
        let port_allow = parse(egress_audit_evaluate(
            &rt,
            &json!({ "url": "https://api.anthropic.com:443/v1" }).to_string(),
        ));
        assert_eq!(port_allow["verdict"], "allow_direct");

        rt.push_response("openshell:config_get", Ok(cfg.clone()));
        rt.push_response(
            "openshell:safe_fetch_check",
            Ok(json!({ "allowed": true, "verdict_code": 2, "verdict": "allow_safe_fetch" })),
        );
        let implicit_sf = parse(egress_audit_evaluate(
            &rt,
            &json!({ "url": "https://other.example.org/", "content": "hi" }).to_string(),
        ));
        assert_eq!(implicit_sf["barrier"], "safe_fetch");

        rt.push_response("openshell:config_get", Ok(cfg));
        let implicit_deny = parse(egress_audit_evaluate(
            &rt,
            &json!({ "url": "https://other.example.org/" }).to_string(),
        ));
        assert_eq!(implicit_deny["verdict"], "deny_policy");

        rt.push_response(
            "openshell:config_get",
            Ok(json!({
                "config": {
                    "network": { "allow_domains": [] },
                    "safe_fetch": { "enabled": false },
                }
            })),
        );
        let sf_off_deny = parse(egress_audit_evaluate(
            &rt,
            &json!({ "url": "https://other.example.org/", "use_safe_fetch": true }).to_string(),
        ));
        assert_eq!(sf_off_deny["verdict"], "deny_policy");

        let fallback = call_openshell_tool(&rt, "openshell:status", &json!({})).expect("fallback");
        assert_eq!(fallback, json!({ "ok": true }));
        rt.push_response("openshell:status", Err("tool error".to_string()));
        assert!(call_openshell_tool(&rt, "openshell:status", &json!({})).is_err());

        assert!(sandbox_preflight(&rt, "{").is_err());
        assert!(policy_reconcile(&rt, "{").is_err());
        assert!(client_bootstrap_plan(&rt, "{").is_err());
        assert!(egress_audit_evaluate(&rt, "{").is_err());
    }
}
