//! Penguin Foundation v0.8 Container 1 (`native`):
//! - Tonic gRPC-only `waddleai.assistant.v1.AssistantService` + `grpc.health.v1`.
//! - Tenant-first JWT + SPIFFE X.509-SVID auth interceptor enforcing OIDC scopes.
//! - Independent readiness from `wasm-host` (`on_extension_failure: Closed | Open`).
//! - UDS-C client to `broker` and UDS-B server for broker-initiated product capabilities.
//! - OTel tracing/metrics (`OTEL_*`, dead exporter never fails requests) + Prometheus `:9090/metrics`.

#![forbid(unsafe_code)]

pub mod auth;
pub mod service;
pub mod telemetry;
pub mod uds_b;

pub use auth::{
    AuthConfig, AuthContext, AuthInterceptor, JwtClaims, SCOPE_ASSISTANT_ADMIN,
    SCOPE_ASSISTANT_READ, SCOPE_ASSISTANT_WRITE,
};
pub use service::{AssistantGrpcService, NativeServiceConfig};
pub use telemetry::{init_observability, serve_prometheus_metrics, NativeMetrics};
pub use uds_b::{UdsBConfig, UdsBServer};
