//! Shared protocol crate for WaddleAI Agentic Assistant (AA) and the
//! Penguin Foundation v0.8 3-container `svc-assistant` data-plane host.

#![forbid(unsafe_code)]

pub mod enums;
pub mod flags;
pub mod identity;
pub mod sanitize;
pub mod uds;

/// Generated gRPC and protobuf types for `waddleai.assistant.v1`.
pub mod pb {
    /// Version 1 of the WaddleAI Assistant gRPC contract.
    pub mod waddleai {
        /// Assistant service namespace.
        pub mod assistant {
            /// `waddleai.assistant.v1` protobuf and Tonic bindings.
            pub mod v1 {
                tonic::include_proto!("waddleai.assistant.v1");
            }
        }
    }
}

/// Supported two-layer API version string for `waddleai.assistant.v1`.
pub const API_VERSION_V1: &str = "v1";

/// Validates that an incoming RPC request carries a supported `api_version`.
pub fn validate_api_version(api_version: &str) -> Result<(), String> {
    if api_version == API_VERSION_V1 {
        Ok(())
    } else if api_version.is_empty() {
        Err("missing required api_version (expected \"v1\")".to_string())
    } else {
        Err(format!(
            "unsupported api_version {api_version:?} (supported: \"{API_VERSION_V1}\")"
        ))
    }
}

pub use enums::{
    BundleClass, EnumParseError, HandoffStatus, HarnessKind, MemoryKind, Mode, OnExtensionFailure,
    PriorityCode, ScopeCode, SeverityCode, TaskStatus,
};
pub use flags::{
    FlagEvaluator, FlagKey, FlagSnapshot, FLAG_APP_AA, FLAG_DISABLE_WASM_EXTENSIONS,
    FLAG_SERVICE_AA,
};
pub use identity::{BundleId, EntityIdError, PublicId, TeamId, TenantId, UserId, WorkspaceId};
pub use sanitize::{PiiSanitizer, SanitizeOptions};
pub use uds::{
    BrokerInvokeRequest, BrokerInvokeResponse, HostCall, HostResponse, InvokeEnd, InvokeStart,
    NativeCapabilityRequest, NativeCapabilityResponse, TraceParent, UdsCodecError, UdsFrame,
};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_api_version_v1_and_rejects_missing_or_unsupported() {
        assert_eq!(validate_api_version(API_VERSION_V1), Ok(()));

        let missing = validate_api_version("").unwrap_err();
        assert!(missing.contains("missing required api_version"));

        let unsupported = validate_api_version("v2").unwrap_err();
        assert!(unsupported.contains("unsupported api_version"));
        assert!(unsupported.contains("v2"));
    }
}
