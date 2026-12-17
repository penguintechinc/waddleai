# syntax=docker/dockerfile:1.7
# Penguin Foundation v0.8 Container 3: svc-assistant-wasm-host
# Zero network, zero secrets, zero DB, rootless non-root runtime, native healthcheck.

FROM rust:1.98-slim-bookworm@sha256:ff521445a372125ed4f76e1453a1f8098f2d05332d1601d30db1c1f62757e730 AS builder

WORKDIR /src
RUN apt-get update && apt-get install -y --no-install-recommends \
    protobuf-compiler \
    && rm -rf /var/lib/apt/lists/*

COPY proto/ /src/proto/
COPY rust/ /src/rust/

RUN cargo build --manifest-path /src/rust/Cargo.toml --release --bin svc-assistant-wasm-host

FROM debian:bookworm-slim@sha256:7c7b2c966bc9ee8cedfeef67e0e279108992c77681fa595db4a9d65c06ccc587 AS runtime

RUN groupadd --gid 10003 appuser \
    && useradd --uid 10003 --gid 10003 --shell /usr/sbin/nologin --create-home appuser \
    && mkdir -p /run/penguin/uds-a/class-s /run/penguin/uds-a/class-a /var/lib/penguin/modules \
    && chown -R appuser:appuser /run/penguin /var/lib/penguin

COPY --from=builder /src/rust/target/release/svc-assistant-wasm-host /usr/local/bin/svc-assistant-wasm-host

USER appuser

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD ["/usr/local/bin/svc-assistant-wasm-host", "healthcheck"]

ENTRYPOINT ["/usr/local/bin/svc-assistant-wasm-host", "serve"]
