//! Penguin Foundation v0.8 UDS-A / UDS-B / UDS-C framing types, W3C `traceparent`
//! propagation, length-prefixed async frame codec, and `SO_PEERCRED` peer UID verification.

use std::fmt;

use serde::{Deserialize, Serialize};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use uuid::Uuid;

use crate::enums::BundleClass;
use crate::identity::{BundleId, TeamId, TenantId};

/// Maximum single UDS frame size (4 MiB) to prevent unbounded memory allocation.
pub const MAX_UDS_FRAME_BYTES: usize = 4 * 1024 * 1024;

/// Error returned while reading, writing, or validating UDS frames.
#[derive(Debug, thiserror::Error)]
pub enum UdsCodecError {
    /// Underlying socket I/O error.
    #[error("UDS I/O error: {0}")]
    Io(#[from] std::io::Error),
    /// Frame exceeded [`MAX_UDS_FRAME_BYTES`].
    #[error("UDS frame size {size} exceeds limit {limit}")]
    FrameTooLarge {
        /// Declared payload size in bytes.
        size: usize,
        /// Configured ceiling in bytes.
        limit: usize,
    },
    /// Frame payload failed JSON serialization or deserialization.
    #[error("UDS frame codec error: {0}")]
    Serde(#[from] serde_json::Error),
    /// Peer UID did not match the configured `SO_PEERCRED` allowlist.
    #[error("peer UID {actual_uid} rejected by SO_PEERCRED allowlist")]
    UnauthorizedPeer {
        /// Actual effective UID reported by the kernel.
        actual_uid: u32,
    },
}

/// W3C Trace Context `traceparent` header (`00-<32-hex-trace-id>-<16-hex-span-id>-<2-hex-flags>`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TraceParent(String);

impl TraceParent {
    /// Generates a new sampled W3C `traceparent` value.
    pub fn generate() -> Self {
        let trace_id = Uuid::new_v4().simple().to_string();
        let span_uuid = Uuid::new_v4().simple().to_string();
        let span_id = &span_uuid[..16];
        Self(format!("00-{trace_id}-{span_id}-01"))
    }

    /// Parses and validates a W3C `traceparent` string.
    pub fn parse(raw: &str) -> Result<Self, String> {
        let trimmed = raw.trim();
        let parts: Vec<&str> = trimmed.split('-').collect();
        if parts.len() != 4 {
            return Err("traceparent must have 4 hyphen-separated segments".to_string());
        }
        let (ver, trace_id, span_id, flags) = (parts[0], parts[1], parts[2], parts[3]);
        if ver.len() != 2 || trace_id.len() != 32 || span_id.len() != 16 || flags.len() != 2 {
            return Err("traceparent segment lengths invalid".to_string());
        }
        if !parts
            .iter()
            .all(|seg| seg.bytes().all(|b| b.is_ascii_hexdigit()))
        {
            return Err("traceparent segments must be lowercase/uppercase hex".to_string());
        }
        Ok(Self(trimmed.to_ascii_lowercase()))
    }

    /// Returns the raw header string.
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl Default for TraceParent {
    fn default() -> Self {
        Self::generate()
    }
}

impl fmt::Display for TraceParent {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

/// UDS-A stream opener sent by `broker` to `wasm-host` to start a single invocation.
/// Scope is bound to the stream, so there is no transferable call id (Foundation §2).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct InvokeStart {
    /// Unique invocation UUID.
    pub invocation_id: Uuid,
    /// Target bundle UUID.
    pub bundle_id: BundleId,
    /// Trust/isolation class (`BundleClass::Service` or `BundleClass::App`).
    pub bundle_class: BundleClass,
    /// Logical entrypoint / hook name.
    pub hook_name: String,
    /// Tenant UUID attested by the broker.
    pub tenant_id: TenantId,
    /// Optional team UUID attested by the broker.
    pub team_id: Option<TeamId>,
    /// Two-layer API version (e.g. `"v1"`).
    pub api_version: String,
    /// W3C traceparent for distributed tracing across UDS-A.
    pub traceparent: TraceParent,
    /// Optional SHA-256 hex digest of the compiled WASM module to run.
    pub module_digest_sha256: String,
    /// Fuel budget for this invocation.
    pub fuel_limit: u64,
    /// Memory ceiling in bytes for this invocation.
    pub max_memory_bytes: usize,
    /// JSON-encoded input payload delivered to the WASM guest.
    pub payload: serde_json::Value,
}

/// UDS-A host capability request sent by `wasm-host` back to `broker` during an invocation.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HostCall {
    /// Per-stream monotonic call identifier.
    pub call_id: u64,
    /// Capability namespace (e.g. `"storage"`, `"native"`, `"memory"`, `"task"`).
    pub capability: String,
    /// Capability operation (e.g. `"put_memory"`, `"list_tasks"`, `"emit_event"`).
    pub operation: String,
    /// W3C traceparent propagated from the active invocation.
    pub traceparent: TraceParent,
    /// Structured JSON arguments.
    pub payload: serde_json::Value,
}

/// UDS-A host capability response returned by `broker` to `wasm-host`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HostResponse {
    /// Matching `call_id` from [`HostCall`].
    pub call_id: u64,
    /// Whether the broker authorized and executed the capability call.
    pub ok: bool,
    /// HTTP/gRPC-style status code (0 = OK, 7 = PERMISSION_DENIED, 3 = INVALID_ARGUMENT, etc.).
    pub status_code: i32,
    /// Structured JSON response payload.
    pub payload: serde_json::Value,
    /// Optional sanitized error message on failure.
    pub error_message: Option<String>,
}

/// UDS-A terminal frame sent by `wasm-host` to `broker` when execution finishes.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct InvokeEnd {
    /// Matching invocation UUID from [`InvokeStart`].
    pub invocation_id: Uuid,
    /// Whether execution completed without trap or fuel/memory exhaustion.
    pub ok: bool,
    /// JSON output produced by the guest.
    pub output: serde_json::Value,
    /// Fuel units consumed during execution.
    pub fuel_consumed: u64,
    /// Optional error message if the guest trapped or exceeded limits.
    pub error_message: Option<String>,
}

/// Discriminated union of all UDS-A frames exchanged between `broker` and `wasm-host`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "frame_type", rename_all = "snake_case")]
pub enum UdsFrame {
    /// Broker -> wasm-host invocation start.
    InvokeStart(InvokeStart),
    /// wasm-host -> broker capability call.
    HostCall(HostCall),
    /// broker -> wasm-host capability response.
    HostResponse(HostResponse),
    /// wasm-host -> broker terminal invocation result.
    InvokeEnd(InvokeEnd),
}

/// UDS-C request sent by `native` to `broker` to invoke a hook or broker-mediated operation.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BrokerInvokeRequest {
    /// Unique request UUID.
    pub request_id: Uuid,
    /// Two-layer API version (must be `"v1"`).
    pub api_version: String,
    /// Authenticated tenant UUID.
    pub tenant_id: TenantId,
    /// Optional authenticated team UUID.
    pub team_id: Option<TeamId>,
    /// Target bundle UUID (when invoking a WASM extension).
    pub bundle_id: BundleId,
    /// Target bundle trust class.
    pub bundle_class: BundleClass,
    /// Hook or operation name.
    pub hook_name: String,
    /// Required OIDC scope for this invocation (e.g. `"assistant:read"` or `"assistant:write"`).
    pub required_scope: String,
    /// Caller's granted OIDC scopes (attested by native auth interceptor).
    pub caller_scopes: Vec<String>,
    /// W3C traceparent.
    pub traceparent: TraceParent,
    /// Structured JSON payload.
    pub payload: serde_json::Value,
}

/// UDS-C response returned by `broker` to `native`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BrokerInvokeResponse {
    /// Matching request UUID.
    pub request_id: Uuid,
    /// Whether the broker authorized and completed the invocation.
    pub ok: bool,
    /// gRPC-compatible status code (0 = OK, 7 = PERMISSION_DENIED, 14 = UNAVAILABLE, etc.).
    pub status_code: i32,
    /// Structured JSON result payload.
    pub payload: serde_json::Value,
    /// Optional sanitized error message.
    pub error_message: Option<String>,
}

/// UDS-B product-native capability callback sent by `broker` to `native`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct NativeCapabilityRequest {
    /// Unique call UUID.
    pub call_id: Uuid,
    /// Tenant UUID bound to the active invocation (re-verified by `native`).
    pub tenant_id: TenantId,
    /// Broker-signed call-context token (`typ = penguin-native-call+jwt` or HMAC/Ed25519 proof).
    pub call_context_token: String,
    /// Capability operation name exposed by `native`.
    pub operation: String,
    /// W3C traceparent.
    pub traceparent: TraceParent,
    /// Structured JSON arguments.
    pub payload: serde_json::Value,
}

/// UDS-B response returned by `native` to `broker`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct NativeCapabilityResponse {
    /// Matching call UUID.
    pub call_id: Uuid,
    /// Whether `native` authorized and completed the capability call.
    pub ok: bool,
    /// Structured JSON response payload.
    pub payload: serde_json::Value,
    /// Optional error message.
    pub error_message: Option<String>,
}

/// Writes a 4-byte big-endian length-prefixed JSON frame to an async writer.
pub async fn write_frame<W, T>(writer: &mut W, frame: &T) -> Result<(), UdsCodecError>
where
    W: AsyncWrite + Unpin,
    T: Serialize,
{
    let bytes = serde_json::to_vec(frame)?;
    if bytes.len() > MAX_UDS_FRAME_BYTES {
        return Err(UdsCodecError::FrameTooLarge {
            size: bytes.len(),
            limit: MAX_UDS_FRAME_BYTES,
        });
    }
    let len_u32 = u32::try_from(bytes.len()).map_err(|_| UdsCodecError::FrameTooLarge {
        size: bytes.len(),
        limit: MAX_UDS_FRAME_BYTES,
    })?;
    writer.write_all(&len_u32.to_be_bytes()).await?;
    writer.write_all(&bytes).await?;
    writer.flush().await?;
    Ok(())
}

/// Reads a 4-byte big-endian length-prefixed JSON frame from an async reader.
pub async fn read_frame<R, T>(reader: &mut R) -> Result<T, UdsCodecError>
where
    R: AsyncRead + Unpin,
    T: for<'de> Deserialize<'de>,
{
    let mut len_buf = [0u8; 4];
    reader.read_exact(&mut len_buf).await?;
    let size = u32::from_be_bytes(len_buf) as usize;
    if size > MAX_UDS_FRAME_BYTES {
        return Err(UdsCodecError::FrameTooLarge {
            size,
            limit: MAX_UDS_FRAME_BYTES,
        });
    }
    let mut payload = vec![0u8; size];
    reader.read_exact(&mut payload).await?;
    let decoded = serde_json::from_slice(&payload)?;
    Ok(decoded)
}

/// Verifies that a connected Unix domain socket peer's effective UID (via `SO_PEERCRED`)
/// is present in `allowed_uids`. If `allowed_uids` is empty, fails closed.
#[cfg(unix)]
pub fn verify_peer_uid(
    stream: &tokio::net::UnixStream,
    allowed_uids: &[u32],
) -> Result<u32, UdsCodecError> {
    let cred = stream.peer_cred()?;
    let uid = cred.uid();
    if allowed_uids.contains(&uid) {
        Ok(uid)
    } else {
        Err(UdsCodecError::UnauthorizedPeer { actual_uid: uid })
    }
}

/// Returns the current process effective UID on Unix (useful for test/local peer allowlists).
#[cfg(unix)]
pub fn current_effective_uid() -> u32 {
    // Reading /proc/self/status avoids unsafe libc::geteuid while keeping #![forbid(unsafe_code)].
    if let Ok(status) = std::fs::read_to_string("/proc/self/status") {
        for line in status.lines() {
            if let Some(rest) = line.strip_prefix("Uid:") {
                let mut parts = rest.split_whitespace();
                let _real = parts.next();
                if let Some(effective) = parts.next() {
                    if let Ok(uid) = effective.parse::<u32>() {
                        return uid;
                    }
                }
            }
        }
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn round_trip_uds_frame_and_traceparent() {
        let tp = TraceParent::generate();
        assert_eq!(TraceParent::parse(tp.as_str()).unwrap(), tp);
        assert!(TraceParent::parse("invalid").is_err());

        let start = UdsFrame::InvokeStart(InvokeStart {
            invocation_id: Uuid::new_v4(),
            bundle_id: BundleId::new_v4(),
            bundle_class: BundleClass::Service,
            hook_name: "handle_hook".to_string(),
            tenant_id: TenantId::new_v4(),
            team_id: Some(TeamId::new_v4()),
            api_version: "v1".to_string(),
            traceparent: tp,
            module_digest_sha256: "abc123".to_string(),
            fuel_limit: 100_000,
            max_memory_bytes: 8 * 1024 * 1024,
            payload: serde_json::json!({"event": "pre_tool_use"}),
        });

        let (mut client, mut server) = tokio::io::duplex(4096);
        write_frame(&mut client, &start).await.unwrap();
        let decoded: UdsFrame = read_frame(&mut server).await.unwrap();
        assert_eq!(decoded, start);
    }

    #[tokio::test]
    async fn traceparent_validation_and_frame_error_paths() {
        let default_tp = TraceParent::default();
        assert_eq!(default_tp.to_string(), default_tp.as_str());

        // Uppercase hex is normalized to lowercase.
        let upper = "00-4BF92F3577B34DA6A3CE929D0E0E4736-00F067AA0BA902B7-01";
        let parsed = TraceParent::parse(upper).unwrap();
        assert_eq!(parsed.as_str(), upper.to_ascii_lowercase());

        // Invalid segment lengths.
        assert!(TraceParent::parse("00-1234-5678-01")
            .unwrap_err()
            .contains("lengths"));
        // Non-hex characters.
        assert!(
            TraceParent::parse("00-zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz-00f067aa0ba902b7-01")
                .unwrap_err()
                .contains("hex")
        );

        // write_frame rejects oversized frames.
        let huge = "a".repeat(MAX_UDS_FRAME_BYTES + 16);
        let (mut w, _r) = tokio::io::duplex(64);
        let err = write_frame(&mut w, &huge).await.unwrap_err();
        assert!(matches!(err, UdsCodecError::FrameTooLarge { .. }));
        assert!(err.to_string().contains("exceeds limit"));

        // read_frame rejects oversized length header.
        let (mut w2, mut r2) = tokio::io::duplex(64);
        let oversized_len = (MAX_UDS_FRAME_BYTES as u32 + 1).to_be_bytes();
        w2.write_all(&oversized_len).await.unwrap();
        let err = read_frame::<_, UdsFrame>(&mut r2).await.unwrap_err();
        assert!(matches!(err, UdsCodecError::FrameTooLarge { .. }));

        // read_frame rejects invalid JSON payload.
        let (mut w3, mut r3) = tokio::io::duplex(64);
        let bad_json = b"{not-json";
        w3.write_all(&(bad_json.len() as u32).to_be_bytes())
            .await
            .unwrap();
        w3.write_all(bad_json).await.unwrap();
        let err = read_frame::<_, UdsFrame>(&mut r3).await.unwrap_err();
        assert!(matches!(err, UdsCodecError::Serde(_)));

        // read_frame surfaces Io error on EOF.
        let (w4, mut r4) = tokio::io::duplex(64);
        drop(w4);
        let err = read_frame::<_, UdsFrame>(&mut r4).await.unwrap_err();
        assert!(matches!(err, UdsCodecError::Io(_)));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn verifies_peer_uid_on_unix_socket_pair() {
        let (s1, _s2) = tokio::net::UnixStream::pair().unwrap();
        let uid = current_effective_uid();
        assert_eq!(verify_peer_uid(&s1, &[uid]).unwrap(), uid);

        let err = verify_peer_uid(&s1, &[]).unwrap_err();
        assert!(matches!(err, UdsCodecError::UnauthorizedPeer { actual_uid } if actual_uid == uid));
        assert!(err.to_string().contains("SO_PEERCRED"));
    }
}
