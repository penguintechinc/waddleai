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
    init_observability_with_endpoint(std::env::var("OTEL_EXPORTER_OTLP_ENDPOINT").ok())
}

fn init_observability_with_endpoint(endpoint: Option<String>) -> Option<SdkTracerProvider> {
    let env_filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));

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
    serve_prometheus_metrics_listener(listener, metrics).await
}

async fn serve_prometheus_metrics_listener(
    listener: TcpListener,
    metrics: Arc<NativeMetrics>,
) -> std::io::Result<()> {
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

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::net::TcpStream;

    #[test]
    fn native_metrics_render_includes_counters_and_histograms() {
        let metrics = NativeMetrics::new().unwrap();
        metrics
            .rpc_requests_total
            .with_label_values(&["HandleHook", "ok"])
            .inc();
        metrics
            .rpc_duration_seconds
            .with_label_values(&["HandleHook"])
            .observe(0.012);
        metrics
            .broker_invoke_duration_seconds
            .with_label_values(&["handle_hook", "ok"])
            .observe(0.004);

        let text = metrics.render_text();
        assert!(text.contains("svc_assistant_rpc_requests_total"));
        assert!(text.contains("svc_assistant_rpc_duration_seconds"));
        assert!(text.contains("svc_assistant_broker_invoke_duration_seconds"));
    }

    #[test]
    fn init_observability_handles_none_blank_and_configured_endpoint() {
        if let Some(p) = init_observability() {
            let _ = p.shutdown();
        }
        assert!(init_observability_with_endpoint(None).is_none());
        assert!(init_observability_with_endpoint(Some("   ".to_string())).is_none());

        let provider =
            init_observability_with_endpoint(Some("http://127.0.0.1:4318/v1/traces".to_string()));
        assert!(provider.is_some());
        if let Some(p) = provider {
            let _ = p.shutdown();
        }

        // Invalid OTLP endpoint URL falls back gracefully without panicking.
        let invalid = init_observability_with_endpoint(Some("http://[::1".to_string()));
        if let Some(p) = invalid {
            let _ = p.shutdown();
        }
    }

    #[tokio::test]
    async fn prometheus_http_serves_metrics_404_and_empty_connections() {
        let metrics = Arc::new(NativeMetrics::new().unwrap());
        metrics
            .rpc_requests_total
            .with_label_values(&["EvaluateDocument", "ok"])
            .inc();

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let metrics_clone = Arc::clone(&metrics);
        let task = tokio::spawn(async move {
            let _ = serve_prometheus_metrics_listener(listener, metrics_clone).await;
        });

        // 1. GET /metrics -> 200 OK with Prometheus payload
        let mut s1 = TcpStream::connect(addr).await.unwrap();
        s1.write_all(b"GET /metrics HTTP/1.1\r\nHost: localhost\r\n\r\n")
            .await
            .unwrap();
        let mut resp1 = String::new();
        s1.read_to_string(&mut resp1).await.unwrap();
        assert!(resp1.starts_with("HTTP/1.1 200 OK\r\n"));
        assert!(resp1.contains("svc_assistant_rpc_requests_total"));

        // 2. GET /unknown -> 404 Not Found
        let mut s2 = TcpStream::connect(addr).await.unwrap();
        s2.write_all(b"GET /unknown HTTP/1.1\r\nHost: localhost\r\n\r\n")
            .await
            .unwrap();
        let mut resp2 = String::new();
        s2.read_to_string(&mut resp2).await.unwrap();
        assert!(resp2.starts_with("HTTP/1.1 404 Not Found\r\n"));
        assert!(resp2.ends_with("not found\n"));

        // 3. Empty connection (EOF immediately)
        let mut s3 = TcpStream::connect(addr).await.unwrap();
        s3.shutdown().await.unwrap();
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;

        task.abort();
    }

    #[tokio::test]
    async fn serve_prometheus_metrics_binds_and_reports_addr_in_use() {
        let metrics = Arc::new(NativeMetrics::new().unwrap());
        // Bind a port first to force bind failure.
        let occupied = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let occupied_addr = occupied.local_addr().unwrap();
        let err = serve_prometheus_metrics(occupied_addr, Arc::clone(&metrics))
            .await
            .unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::AddrInUse);

        // Binding to ephemeral port succeeds until aborted.
        let ok_task = tokio::spawn(async move {
            let _ = serve_prometheus_metrics("127.0.0.1:0".parse().unwrap(), metrics).await;
        });
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        ok_task.abort();
    }
}
