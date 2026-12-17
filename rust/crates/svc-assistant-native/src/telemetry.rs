//! OpenTelemetry (`OTEL_*`) tracing/metrics initialization (fail-safe: dead exporter
//! never breaks requests) and Prometheus `:9090/metrics` HTTP/1.1 exporter with ZERO Axum.

use std::net::SocketAddr;
use std::sync::Arc;

use opentelemetry::trace::TracerProvider as _;
use opentelemetry_otlp::WithExportConfig;
use opentelemetry_sdk::trace::SdkTracerProvider;
use prometheus::{
    Encoder, HistogramOpts, HistogramVec, IntCounterVec, Opts, Registry, TextEncoder,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tracing_subscriber::layer::SubscriberExt;
use tracing_subscriber::util::SubscriberInitExt;
use tracing_subscriber::EnvFilter;

/// Prometheus metrics registry for `svc-assistant-native`.
#[derive(Clone)]
pub struct NativeMetrics {
    /// Underlying Prometheus registry.
    pub registry: Registry,
    /// Total gRPC RPC calls by `(method, status)`.
    pub rpc_requests_total: IntCounterVec,
    /// gRPC RPC latency histogram in seconds by `(method)`.
    pub rpc_duration_seconds: HistogramVec,
    /// UDS-C broker invocation latency histogram in seconds by `(hook, outcome)`.
    pub broker_invoke_duration_seconds: HistogramVec,
}

impl NativeMetrics {
    /// Creates and registers all native Prometheus counters and histograms.
    pub fn new() -> Result<Self, prometheus::Error> {
        let registry = Registry::new();

        let rpc_requests_total = IntCounterVec::new(
            Opts::new(
                "svc_assistant_rpc_requests_total",
                "Total gRPC requests handled by svc-assistant-native",
            ),
            &["method", "status"],
        )?;
        registry.register(Box::new(rpc_requests_total.clone()))?;

        let rpc_duration_seconds = HistogramVec::new(
            HistogramOpts::new(
                "svc_assistant_rpc_duration_seconds",
                "Latency of gRPC RPCs handled by svc-assistant-native",
            )
            .buckets(vec![
                0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5,
            ]),
            &["method"],
        )?;
        registry.register(Box::new(rpc_duration_seconds.clone()))?;

        let broker_invoke_duration_seconds = HistogramVec::new(
            HistogramOpts::new(
                "svc_assistant_broker_invoke_duration_seconds",
                "Latency of UDS-C broker invocations from svc-assistant-native",
            )
            .buckets(vec![0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0]),
            &["hook", "outcome"],
        )?;
        registry.register(Box::new(broker_invoke_duration_seconds.clone()))?;

        Ok(Self {
            registry,
            rpc_requests_total,
            rpc_duration_seconds,
            broker_invoke_duration_seconds,
        })
    }

    /// Renders all registered metrics in Prometheus text exposition format.
    pub fn render_text(&self) -> String {
        let encoder = TextEncoder::new();
        let metric_families = self.registry.gather();
        let mut buf = Vec::new();
        if encoder.encode(&metric_families, &mut buf).is_ok() {
            String::from_utf8(buf).unwrap_or_default()
        } else {
            String::new()
        }
    }
}

/// Initializes `tracing` + optional OTLP exporter configured solely via standard `OTEL_*`
/// environment variables. A dead or unconfigured OTLP exporter never prevents startup or fails requests.
pub fn init_observability() -> Option<SdkTracerProvider> {
    let env_filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));

    let endpoint = std::env::var("OTEL_EXPORTER_OTLP_ENDPOINT").ok();
    if let Some(ep) = endpoint.filter(|s| !s.trim().is_empty()) {
        let exporter = opentelemetry_otlp::SpanExporter::builder()
            .with_http()
            .with_endpoint(ep)
            .build();
        match exporter {
            Ok(exp) => {
                let provider = SdkTracerProvider::builder()
                    .with_simple_exporter(exp)
                    .build();
                let tracer = provider.tracer("svc-assistant-native");
                let otel_layer = tracing_opentelemetry::layer().with_tracer(tracer);
                let _ = tracing_subscriber::registry()
                    .with(env_filter)
                    .with(tracing_subscriber::fmt::layer())
                    .with(otel_layer)
                    .try_init();
                return Some(provider);
            }
            Err(err) => {
                // Dead/misconfigured exporter never breaks the app (critical-rules.md).
                let _ = tracing_subscriber::registry()
                    .with(env_filter)
                    .with(tracing_subscriber::fmt::layer())
                    .try_init();
                tracing::warn!(error = %err, "OTLP exporter init failed; continuing with local tracing");
                return None;
            }
        }
    }

    let _ = tracing_subscriber::registry()
        .with(env_filter)
        .with(tracing_subscriber::fmt::layer())
        .try_init();
    None
}

/// Serves Prometheus `/metrics` on `bind_addr` (default `:9090`) using raw `TcpListener`
/// HTTP/1.1 framing — keeping `svc-assistant-native` completely free of Axum/REST frameworks.
pub async fn serve_prometheus_metrics(
    bind_addr: SocketAddr,
    metrics: Arc<NativeMetrics>,
) -> std::io::Result<()> {
    let listener = TcpListener::bind(bind_addr).await?;
    tracing::info!(addr = %bind_addr, "serving Prometheus metrics on /metrics");

    loop {
        let (mut stream, _) = listener.accept().await?;
        let metrics_clone = Arc::clone(&metrics);
        tokio::spawn(async move {
            let mut req_buf = [0u8; 1024];
            if let Ok(n) = stream.read(&mut req_buf).await {
                if n == 0 {
                    return;
                }
                let req_str = String::from_utf8_lossy(&req_buf[..n]);
                let first_line = req_str.lines().next().unwrap_or("");
                let (status_line, content_type, body) = if first_line.starts_with("GET /metrics") {
                    (
                        "HTTP/1.1 200 OK",
                        "text/plain; version=0.0.4; charset=utf-8",
                        metrics_clone.render_text(),
                    )
                } else {
                    (
                        "HTTP/1.1 404 Not Found",
                        "text/plain; charset=utf-8",
                        "not found\n".to_string(),
                    )
                };
                let response = format!(
                    "{status_line}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = stream.write_all(response.as_bytes()).await;
                let _ = stream.shutdown().await;
            }
        });
    }
}
