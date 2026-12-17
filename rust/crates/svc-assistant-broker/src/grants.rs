//! Authz and grant cache with startup seeding, lazy-loading on miss, and per-key
//! generation counters to prevent TOCTOU races without ever holding a lock across `.await`.

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, RwLock};

use aa_protocol::{BundleClass, BundleId, TenantId};
use async_trait::async_trait;
use chrono::Utc;
use serde::{Deserialize, Serialize};

/// Composite lookup key for a tenant's grant to a specific bundle.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct GrantKey {
    /// Tenant UUID.
    pub tenant_id: TenantId,
    /// Target bundle UUID.
    pub bundle_id: BundleId,
}

/// Verified grant row authorizing a bundle to run for a tenant with specific scopes.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct GrantRecord {
    /// Tenant UUID bound to this grant.
    pub tenant_id: TenantId,
    /// Target bundle UUID.
    pub bundle_id: BundleId,
    /// Bundle trust class (Class S or Class A).
    pub bundle_class: BundleClass,
    /// Expected SHA-256 hex digest of the WASM module authorized by this grant.
    pub module_digest_sha256: String,
    /// Flat OIDC-style scopes granted (e.g. `"assistant:read"`, `"assistant:write"`).
    pub scopes: Vec<String>,
    /// Expiration timestamp in Unix milliseconds.
    pub expires_at_unix_ms: i64,
    /// Whether this grant has been explicitly revoked.
    pub revoked: bool,
}

/// Errors produced during grant lookup or authorization.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum GrantError {
    /// No grant exists for `(tenant_id, bundle_id)`.
    #[error("grant not found for tenant {tenant_id} and bundle {bundle_id}")]
    NotFound {
        /// Tenant UUID.
        tenant_id: TenantId,
        /// Bundle UUID.
        bundle_id: BundleId,
    },
    /// Grant has been revoked or bundle/digest is on the deny list.
    #[error("grant or bundle is revoked/denied: {reason}")]
    Revoked {
        /// Reason for denial.
        reason: String,
    },
    /// Grant has expired.
    #[error("grant expired at {expires_at_unix_ms}")]
    Expired {
        /// Grant expiration timestamp in Unix ms.
        expires_at_unix_ms: i64,
    },
    /// Required OIDC scope is not covered by the grant.
    #[error("missing required scope {required_scope:?}")]
    MissingScope {
        /// Required scope string.
        required_scope: String,
    },
    /// Bundle class does not match the grant.
    #[error("bundle class mismatch: grant={grant_class}, requested={requested_class}")]
    ClassMismatch {
        /// Class in the grant.
        grant_class: BundleClass,
        /// Class requested by the invocation.
        requested_class: BundleClass,
    },
    /// Underlying grant source failed.
    #[error("grant source error: {0}")]
    SourceError(String),
}

/// Async source for lazy-loading grants on cache miss (e.g. Postgres `cfg_ro` replica).
#[async_trait]
pub trait GrantSource: Send + Sync {
    /// Loads a single verified grant row for `key`, returning `Ok(None)` if absent.
    async fn load_grant(&self, key: GrantKey) -> Result<Option<GrantRecord>, GrantError>;
}

/// No-op grant source returning `None` for all misses (for purely seeded deployments/tests).
#[derive(Debug, Default)]
pub struct EmptyGrantSource;

#[async_trait]
impl GrantSource for EmptyGrantSource {
    async fn load_grant(&self, _key: GrantKey) -> Result<Option<GrantRecord>, GrantError> {
        Ok(None)
    }
}

#[derive(Debug, Clone)]
struct CacheEntry {
    generation: u64,
    grant: Option<GrantRecord>,
}

/// Thread-safe grant cache with startup seeding, lazy-load on miss, deny-list checks,
/// and per-key generation counters (never holds a lock across `.await`).
pub struct GrantCache {
    entries: RwLock<HashMap<GrantKey, CacheEntry>>,
    generations: RwLock<HashMap<GrantKey, u64>>,
    denied_digests: RwLock<HashSet<String>>,
    denied_bundles: RwLock<HashSet<BundleId>>,
    source: Arc<dyn GrantSource>,
}

impl GrantCache {
    /// Creates a new [`GrantCache`] backed by `source` for cache misses.
    pub fn new(source: Arc<dyn GrantSource>) -> Self {
        Self {
            entries: RwLock::new(HashMap::new()),
            generations: RwLock::new(HashMap::new()),
            denied_digests: RwLock::new(HashSet::new()),
            denied_bundles: RwLock::new(HashSet::new()),
            source,
        }
    }

    /// Seeds initial grants at startup (bumping each key's generation counter).
    pub fn seed_grants(&self, grants: impl IntoIterator<Item = GrantRecord>) {
        let mut gens = self.generations.write().expect("generations lock poisoned");
        let mut entries = self.entries.write().expect("entries lock poisoned");
        for grant in grants {
            let key = GrantKey {
                tenant_id: grant.tenant_id,
                bundle_id: grant.bundle_id,
            };
            let next_gen = gens.entry(key).or_insert(0);
            *next_gen += 1;
            entries.insert(
                key,
                CacheEntry {
                    generation: *next_gen,
                    grant: Some(grant),
                },
            );
        }
    }

    /// Invalidates a cached grant key and bumps its generation counter so any in-flight
    /// lazy-load started before this invalidation cannot install stale data (no TOCTOU).
    pub fn invalidate(&self, key: GrantKey) -> u64 {
        let mut gens = self.generations.write().expect("generations lock poisoned");
        let mut entries = self.entries.write().expect("entries lock poisoned");
        let next_gen = gens.entry(key).or_insert(0);
        *next_gen += 1;
        entries.remove(&key);
        *next_gen
    }

    /// Adds a module SHA-256 digest to the deny list.
    pub fn deny_digest(&self, digest_sha256: impl Into<String>) {
        self.denied_digests
            .write()
            .expect("denied_digests lock poisoned")
            .insert(digest_sha256.into().to_ascii_lowercase());
    }

    /// Adds a bundle UUID to the deny list.
    pub fn deny_bundle(&self, bundle_id: BundleId) {
        self.denied_bundles
            .write()
            .expect("denied_bundles lock poisoned")
            .insert(bundle_id);
    }

    /// Returns the cached grant or lazy-loads it from `source` without holding any lock
    /// across `.await`. Uses the per-key generation counter to discard stale loads.
    pub async fn get_or_load(&self, key: GrantKey) -> Result<Option<GrantRecord>, GrantError> {
        let observed_gen = {
            let entries = self.entries.read().expect("entries lock poisoned");
            let gens = self.generations.read().expect("generations lock poisoned");
            let current_gen = gens.get(&key).copied().unwrap_or(0);
            if let Some(entry) = entries.get(&key) {
                if entry.generation == current_gen {
                    return Ok(entry.grant.clone());
                }
            }
            current_gen
        };

        // Lock is dropped before awaiting the external source!
        let loaded = self.source.load_grant(key).await?;

        // Re-acquire lock and only commit if the key's generation did not advance during `.await`.
        let gens = self.generations.read().expect("generations lock poisoned");
        let current_gen = gens.get(&key).copied().unwrap_or(0);
        if current_gen == observed_gen {
            let mut entries = self.entries.write().expect("entries lock poisoned");
            entries.insert(
                key,
                CacheEntry {
                    generation: current_gen,
                    grant: loaded.clone(),
                },
            );
            Ok(loaded)
        } else {
            // Another writer updated or invalidated this key while we were loading;
            // return whatever is currently authoritative instead of installing stale state.
            let entries = self.entries.read().expect("entries lock poisoned");
            Ok(entries.get(&key).and_then(|e| e.grant.clone()))
        }
    }

    /// Authorizes an invocation for `(tenant_id, bundle_id, bundle_class, required_scope)`.
    /// Fails closed on missing grant, deny-list hit, revocation, expiration, or missing scope.
    pub async fn authorize(
        &self,
        tenant_id: TenantId,
        bundle_id: BundleId,
        bundle_class: BundleClass,
        required_scope: &str,
    ) -> Result<GrantRecord, GrantError> {
        if self
            .denied_bundles
            .read()
            .expect("denied_bundles lock poisoned")
            .contains(&bundle_id)
        {
            return Err(GrantError::Revoked {
                reason: format!("bundle {bundle_id} is on deny list"),
            });
        }

        let key = GrantKey {
            tenant_id,
            bundle_id,
        };
        let grant = self.get_or_load(key).await?.ok_or(GrantError::NotFound {
            tenant_id,
            bundle_id,
        })?;

        if grant.revoked {
            return Err(GrantError::Revoked {
                reason: "grant marked revoked".to_string(),
            });
        }

        if self
            .denied_digests
            .read()
            .expect("denied_digests lock poisoned")
            .contains(&grant.module_digest_sha256.to_ascii_lowercase())
        {
            return Err(GrantError::Revoked {
                reason: format!("digest {} is on deny list", grant.module_digest_sha256),
            });
        }

        if grant.bundle_class != bundle_class {
            return Err(GrantError::ClassMismatch {
                grant_class: grant.bundle_class,
                requested_class: bundle_class,
            });
        }

        let now_ms = Utc::now().timestamp_millis();
        if grant.expires_at_unix_ms <= now_ms {
            return Err(GrantError::Expired {
                expires_at_unix_ms: grant.expires_at_unix_ms,
            });
        }

        let has_scope = grant
            .scopes
            .iter()
            .any(|s| s == required_scope || s == "assistant:admin" || s == "*:admin");
        if !has_scope {
            return Err(GrantError::MissingScope {
                required_scope: required_scope.to_string(),
            });
        }

        Ok(grant)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::sync::Notify;

    struct SlowGrantSource {
        record: GrantRecord,
        started: Arc<Notify>,
        proceed: Arc<Notify>,
    }

    #[async_trait]
    impl GrantSource for SlowGrantSource {
        async fn load_grant(&self, _key: GrantKey) -> Result<Option<GrantRecord>, GrantError> {
            self.started.notify_one();
            self.proceed.notified().await;
            Ok(Some(self.record.clone()))
        }
    }

    #[tokio::test]
    async fn generation_counter_prevents_stale_lazy_load_toctou() {
        let tenant = TenantId::new_v4();
        let bundle = BundleId::new_v4();
        let started = Arc::new(Notify::new());
        let proceed = Arc::new(Notify::new());
        let stale_record = GrantRecord {
            tenant_id: tenant,
            bundle_id: bundle,
            bundle_class: BundleClass::Service,
            module_digest_sha256: "deadbeef".to_string(),
            scopes: vec!["assistant:read".to_string()],
            expires_at_unix_ms: Utc::now().timestamp_millis() + 60_000,
            revoked: false,
        };

        let cache = Arc::new(GrantCache::new(Arc::new(SlowGrantSource {
            record: stale_record,
            started: Arc::clone(&started),
            proceed: Arc::clone(&proceed),
        })));

        let key = GrantKey {
            tenant_id: tenant,
            bundle_id: bundle,
        };

        let cache_clone = Arc::clone(&cache);
        let load_task = tokio::spawn(async move { cache_clone.get_or_load(key).await });

        started.notified().await;
        // Invalidate while the lazy load is in-flight!
        cache.invalidate(key);
        proceed.notify_one();

        let res = load_task.await.unwrap().unwrap();
        // Stale load was discarded because generation counter advanced during `.await`.
        assert!(res.is_none());
    }

    struct StaticGrantSource {
        response: Result<Option<GrantRecord>, GrantError>,
    }

    #[async_trait]
    impl GrantSource for StaticGrantSource {
        async fn load_grant(&self, _key: GrantKey) -> Result<Option<GrantRecord>, GrantError> {
            self.response.clone()
        }
    }

    fn make_grant(tenant_id: TenantId, bundle_id: BundleId) -> GrantRecord {
        GrantRecord {
            tenant_id,
            bundle_id,
            bundle_class: BundleClass::Service,
            module_digest_sha256: "AbCdEf0123456789".to_string(),
            scopes: vec!["assistant:read".to_string()],
            expires_at_unix_ms: Utc::now().timestamp_millis() + 60_000,
            revoked: false,
        }
    }

    #[tokio::test]
    async fn lazy_load_hit_miss_source_error_and_authorize_deny_paths() {
        let tenant = TenantId::new_v4();
        let bundle = BundleId::new_v4();
        let key = GrantKey {
            tenant_id: tenant,
            bundle_id: bundle,
        };

        // EmptyGrantSource returns Ok(None) and caches the miss.
        let empty_cache = GrantCache::new(Arc::new(EmptyGrantSource));
        assert!(empty_cache.get_or_load(key).await.unwrap().is_none());
        assert!(empty_cache.get_or_load(key).await.unwrap().is_none());
        assert!(matches!(
            empty_cache
                .authorize(tenant, bundle, BundleClass::Service, "assistant:read")
                .await,
            Err(GrantError::NotFound { .. })
        ));

        // SourceError propagates on miss.
        let err_cache = GrantCache::new(Arc::new(StaticGrantSource {
            response: Err(GrantError::SourceError("db offline".to_string())),
        }));
        assert!(matches!(
            err_cache.get_or_load(key).await,
            Err(GrantError::SourceError(ref msg)) if msg == "db offline"
        ));

        // Lazy load Ok(Some(grant)) caches and hits on subsequent calls.
        let record = make_grant(tenant, bundle);
        let lazy_cache = GrantCache::new(Arc::new(StaticGrantSource {
            response: Ok(Some(record.clone())),
        }));
        let loaded = lazy_cache.get_or_load(key).await.unwrap().unwrap();
        assert_eq!(loaded, record);
        let cached = lazy_cache.get_or_load(key).await.unwrap().unwrap();
        assert_eq!(cached, record);

        // Authorized with exact scope.
        lazy_cache
            .authorize(tenant, bundle, BundleClass::Service, "assistant:read")
            .await
            .unwrap();

        // Missing scope fails closed.
        assert!(matches!(
            lazy_cache
                .authorize(tenant, bundle, BundleClass::Service, "assistant:write")
                .await,
            Err(GrantError::MissingScope { ref required_scope }) if required_scope == "assistant:write"
        ));

        // Class mismatch fails closed.
        assert!(matches!(
            lazy_cache
                .authorize(tenant, bundle, BundleClass::App, "assistant:read")
                .await,
            Err(GrantError::ClassMismatch {
                grant_class: BundleClass::Service,
                requested_class: BundleClass::App,
            })
        ));

        // Admin wildcard scope grants any scope.
        let mut admin_grant = record.clone();
        admin_grant.scopes = vec!["assistant:admin".to_string()];
        lazy_cache.seed_grants(vec![admin_grant]);
        lazy_cache
            .authorize(tenant, bundle, BundleClass::Service, "assistant:delete")
            .await
            .unwrap();

        // Expired grant fails closed.
        let mut expired = record.clone();
        expired.expires_at_unix_ms = Utc::now().timestamp_millis() - 1_000;
        lazy_cache.seed_grants(vec![expired]);
        assert!(matches!(
            lazy_cache
                .authorize(tenant, bundle, BundleClass::Service, "assistant:read")
                .await,
            Err(GrantError::Expired { .. })
        ));

        // Revoked grant fails closed.
        let mut revoked = record.clone();
        revoked.revoked = true;
        lazy_cache.seed_grants(vec![revoked]);
        assert!(matches!(
            lazy_cache
                .authorize(tenant, bundle, BundleClass::Service, "assistant:read")
                .await,
            Err(GrantError::Revoked { .. })
        ));

        // Denied digest (case-insensitive) fails closed.
        lazy_cache.seed_grants(vec![record.clone()]);
        lazy_cache.deny_digest("abcdef0123456789");
        assert!(matches!(
            lazy_cache
                .authorize(tenant, bundle, BundleClass::Service, "assistant:read")
                .await,
            Err(GrantError::Revoked { ref reason }) if reason.contains("digest")
        ));

        // Denied bundle fails closed before grant lookup.
        lazy_cache.deny_bundle(bundle);
        assert!(matches!(
            lazy_cache
                .authorize(tenant, bundle, BundleClass::Service, "assistant:read")
                .await,
            Err(GrantError::Revoked { ref reason }) if reason.contains("bundle")
        ));
    }
}
