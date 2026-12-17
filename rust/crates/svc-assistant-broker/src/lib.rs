//! Penguin Foundation v0.8 Container 2 (`broker`):
//! - Authz & grant cache (seeded + lazy-loaded on miss + per-key generation counter, no lock across `.await`).
//! - Bundle manifest SHA-256 + Ed25519 verification and PostHog flag gate (`waddleai.service.aa` default OFF).
//! - Tenant-scoped broker-mediated storage for AA EA, TPM (with 5-min `done` age-off), and DEV code graph.
//! - UDS-C server (`native` -> `broker`), UDS-A client (`broker` -> `wasm-host` with `SO_PEERCRED`),
//!   and UDS-B client (`broker` -> `native` product capabilities).

#![forbid(unsafe_code)]

pub mod bundle;
pub mod grants;
pub mod server;
pub mod store;

pub use bundle::{BundleError, BundleManifest, BundleVerifier};
pub use grants::{GrantCache, GrantError, GrantKey, GrantRecord, GrantSource};
pub use server::{BrokerConfig, BrokerServer};
pub use store::{
    AssistantStore, BoardEntity, CodeGraphEdgeEntity, CodeGraphNodeEntity, HandoffEntity,
    InMemoryAssistantStore, LessonEntity, MemoryEntity, RuleEntity, StoreError, TaskEntity,
    DONE_TASK_AGE_OFF_MS,
};
