//! PostHog feature flag keys and fail-safe evaluator for Agentic Assistant.
//!
//! Per PenguinTech critical rules:
//! - Feature flags (`waddleai.service.aa`, `waddleai.app.aa`) default **OFF** until validated.
//! - Core platform kill-switches (`waddleai.disable-wasm-extensions`) default **OFF**
//!   (meaning the platform mechanism is enabled unless explicitly killed).

use std::collections::HashMap;
use std::sync::RwLock;

use serde::{Deserialize, Serialize};

use crate::identity::TenantId;

/// PostHog flag gating the Agentic Assistant Class S service bundle (default OFF).
pub const FLAG_SERVICE_AA: &str = "waddleai.service.aa";

/// PostHog flag gating Agentic Assistant Class A app bundles (default OFF).
pub const FLAG_APP_AA: &str = "waddleai.app.aa";

/// Opt-out kill-switch for WASM extension execution (unseen/OFF = enabled, ON = disabled).
pub const FLAG_DISABLE_WASM_EXTENSIONS: &str = "waddleai.disable-wasm-extensions";

/// Strongly-typed feature flag key.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct FlagKey(String);

impl FlagKey {
    /// Creates a new [`FlagKey`].
    pub fn new(key: impl Into<String>) -> Self {
        Self(key.into())
    }

    /// Returns the string representation of this flag key.
    pub fn as_str(&self) -> &str {
        &self.0
    }

    /// Returns `true` if this flag is an opt-out kill-switch (`*.disable-*`).
    pub fn is_opt_out_kill_switch(&self) -> bool {
        self.0.contains(".disable-")
    }
}

/// Snapshot of evaluated boolean flags for a tenant (last-known cached values).
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct FlagSnapshot {
    /// Map of `flag_key -> enabled`.
    pub flags: HashMap<String, bool>,
}

/// Thread-safe, fail-safe PostHog flag evaluator with per-tenant overrides and
/// last-known-good caching. Never panics or crashes if the flag source is offline.
#[derive(Debug, Default)]
pub struct FlagEvaluator {
    /// Global/default flag overrides (still default OFF for unseen keys).
    defaults: RwLock<HashMap<String, bool>>,
    /// Tenant-scoped cached flag snapshots.
    per_tenant: RwLock<HashMap<TenantId, HashMap<String, bool>>>,
}

impl FlagEvaluator {
    /// Creates a new evaluator with all feature flags defaulting to OFF.
    pub fn new() -> Self {
        Self::default()
    }

    /// Sets a default flag value (e.g., seeded from config/last-known cache).
    pub fn set_default(&self, key: impl Into<String>, enabled: bool) {
        if let Ok(mut guard) = self.defaults.write() {
            guard.insert(key.into(), enabled);
        }
    }

    /// Updates the cached flag value for a specific tenant.
    pub fn set_for_tenant(&self, tenant_id: TenantId, key: impl Into<String>, enabled: bool) {
        if let Ok(mut guard) = self.per_tenant.write() {
            guard
                .entry(tenant_id)
                .or_default()
                .insert(key.into(), enabled);
        }
    }

    /// Evaluates a flag for `tenant_id`. Unseen flags ALWAYS return `false` (default OFF).
    pub fn is_enabled(&self, tenant_id: TenantId, key: &str) -> bool {
        if let Ok(guard) = self.per_tenant.read() {
            if let Some(tenant_flags) = guard.get(&tenant_id) {
                if let Some(&val) = tenant_flags.get(key) {
                    return val;
                }
            }
        }
        if let Ok(guard) = self.defaults.read() {
            if let Some(&val) = guard.get(key) {
                return val;
            }
        }
        false
    }

    /// Returns `true` if the `waddleai.service.aa` service bundle is enabled for `tenant_id`
    /// and the `waddleai.disable-wasm-extensions` kill-switch is NOT active.
    pub fn is_service_aa_enabled(&self, tenant_id: TenantId) -> bool {
        !self.is_enabled(tenant_id, FLAG_DISABLE_WASM_EXTENSIONS)
            && self.is_enabled(tenant_id, FLAG_SERVICE_AA)
    }

    /// Returns `true` if `waddleai.app.aa` app bundles are enabled for `tenant_id`
    /// and the `waddleai.disable-wasm-extensions` kill-switch is NOT active.
    pub fn is_app_aa_enabled(&self, tenant_id: TenantId) -> bool {
        !self.is_enabled(tenant_id, FLAG_DISABLE_WASM_EXTENSIONS)
            && self.is_enabled(tenant_id, FLAG_APP_AA)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unseen_flags_default_off_and_kill_switch_overrides() {
        let eval = FlagEvaluator::new();
        let tenant = TenantId::new_v4();

        assert!(!eval.is_enabled(tenant, FLAG_SERVICE_AA));
        assert!(!eval.is_enabled(tenant, FLAG_APP_AA));
        assert!(!eval.is_service_aa_enabled(tenant));
        assert!(!eval.is_app_aa_enabled(tenant));

        eval.set_for_tenant(tenant, FLAG_SERVICE_AA, true);
        assert!(eval.is_service_aa_enabled(tenant));
        assert!(!eval.is_app_aa_enabled(tenant));

        eval.set_for_tenant(tenant, FLAG_DISABLE_WASM_EXTENSIONS, true);
        assert!(!eval.is_service_aa_enabled(tenant));
        assert!(!eval.is_app_aa_enabled(tenant));
    }

    #[test]
    fn flag_key_defaults_overrides_and_snapshot() {
        let ks = FlagKey::new(FLAG_DISABLE_WASM_EXTENSIONS);
        assert_eq!(ks.as_str(), FLAG_DISABLE_WASM_EXTENSIONS);
        assert!(ks.is_opt_out_kill_switch());

        let normal = FlagKey::new(FLAG_APP_AA);
        assert_eq!(normal.as_str(), FLAG_APP_AA);
        assert!(!normal.is_opt_out_kill_switch());

        let mut snap = FlagSnapshot::default();
        snap.flags.insert(FLAG_APP_AA.to_string(), true);
        let json = serde_json::to_string(&snap).unwrap();
        let decoded: FlagSnapshot = serde_json::from_str(&json).unwrap();
        assert_eq!(decoded.flags.get(FLAG_APP_AA), Some(&true));

        let eval = FlagEvaluator::new();
        let tenant_a = TenantId::new_v4();
        let tenant_b = TenantId::new_v4();

        // Global default applies when tenant has no override.
        eval.set_default(FLAG_APP_AA, true);
        assert!(eval.is_app_aa_enabled(tenant_a));
        assert!(eval.is_app_aa_enabled(tenant_b));

        // Tenant override takes precedence over default (even when false).
        eval.set_for_tenant(tenant_a, FLAG_APP_AA, false);
        assert!(!eval.is_app_aa_enabled(tenant_a));
        assert!(eval.is_app_aa_enabled(tenant_b));

        // Tenant has a map entry for one key, falls back to default for another, and false for unseen.
        eval.set_default(FLAG_SERVICE_AA, true);
        assert!(eval.is_enabled(tenant_a, FLAG_SERVICE_AA));
        assert!(!eval.is_enabled(tenant_a, "waddleai.unseen"));
    }
}
