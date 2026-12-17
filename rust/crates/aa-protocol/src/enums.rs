//! Strongly-typed `SMALLINT` (`i16`) integer enums shared across PostgreSQL
//! storage, gRPC payloads, and Foundation UDS framing to prevent string drift.

use std::fmt;
use std::str::FromStr;

use serde::{Deserialize, Serialize};

/// Error returned when parsing an unrecognized numeric code or string label.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum EnumParseError {
    /// Numeric enum code did not match any known variant.
    #[error("unknown {enum_name} numeric code: {value}")]
    UnknownCode {
        /// Target enum type name.
        enum_name: &'static str,
        /// Unrecognized numeric discriminant.
        value: i64,
    },
    /// String label did not match any known variant.
    #[error("unknown {enum_name} string value: {value:?}")]
    UnknownLabel {
        /// Target enum type name.
        enum_name: &'static str,
        /// Unrecognized string label.
        value: String,
    },
}

macro_rules! define_i16_enum {
    (
        $(#[$enum_meta:meta])*
        pub enum $name:ident {
            $(
                $(#[$var_meta:meta])*
                $variant:ident = $code:expr => $label:expr
            ),+ $(,)?
        }
    ) => {
        $(#[$enum_meta])*
        #[repr(i16)]
        #[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
        #[serde(rename_all = "snake_case")]
        pub enum $name {
            $(
                $(#[$var_meta])*
                $variant = $code,
            )+
        }

        impl $name {
            /// All defined variants in canonical discriminant order.
            pub const ALL: &'static [Self] = &[
                $(Self::$variant,)+
            ];

            /// Returns the stable `SMALLINT` (`i16`) database and wire code.
            pub const fn as_i16(self) -> i16 {
                self as i16
            }

            /// Returns the wire code widened to `i32` for protobuf fields.
            pub const fn as_i32(self) -> i32 {
                self as i32
            }

            /// Returns the canonical snake_case string label for display and logs.
            pub const fn as_str(self) -> &'static str {
                match self {
                    $(Self::$variant => $label,)+
                }
            }
        }

        impl fmt::Display for $name {
            fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str(self.as_str())
            }
        }

        impl From<$name> for i16 {
            fn from(value: $name) -> Self {
                value.as_i16()
            }
        }

        impl From<$name> for i32 {
            fn from(value: $name) -> Self {
                value.as_i32()
            }
        }

        impl TryFrom<i16> for $name {
            type Error = EnumParseError;

            fn try_from(value: i16) -> Result<Self, EnumParseError> {
                match value {
                    $($code => Ok(Self::$variant),)+
                    _ => Err(EnumParseError::UnknownCode {
                        enum_name: stringify!($name),
                        value: i64::from(value),
                    }),
                }
            }
        }

        impl TryFrom<i32> for $name {
            type Error = EnumParseError;

            fn try_from(value: i32) -> Result<Self, EnumParseError> {
                let code = i16::try_from(value).map_err(|_| EnumParseError::UnknownCode {
                    enum_name: stringify!($name),
                    value: i64::from(value),
                })?;
                Self::try_from(code)
            }
        }

        impl FromStr for $name {
            type Err = EnumParseError;

            fn from_str(s: &str) -> Result<Self, Self::Err> {
                let normalized = s.trim().to_ascii_lowercase();
                match normalized.as_str() {
                    $($label => Ok(Self::$variant),)+
                    _ => Err(EnumParseError::UnknownLabel {
                        enum_name: stringify!($name),
                        value: s.to_string(),
                    }),
                }
            }
        }
    };
}

define_i16_enum! {
    /// Operational mode of the Agentic Assistant (EA, TPM, DEV, or combined).
    pub enum Mode {
        /// Executive Assistant: memories, preferences, notes, and recall.
        Ea = 1 => "ea",
        /// Technical Program Manager: Kanban boards, tasks, handoffs, rules, lessons.
        Tpm = 2 => "tpm",
        /// Developer: code graph, symbol recall, diagnostics, and doc watches.
        Dev = 3 => "dev",
        /// All modes active concurrently.
        All = 4 => "all",
    }
}

define_i16_enum! {
    /// Lifecycle status of a TPM Kanban task.
    pub enum TaskStatus {
        /// Queued in backlog.
        Backlog = 1 => "backlog",
        /// Actively being worked on.
        InProgress = 2 => "in_progress",
        /// Waiting on an external dependency or decision.
        Blocked = 3 => "blocked",
        /// Awaiting review or verification.
        Review = 4 => "review",
        /// Completed (subject to 5-minute active board age-off).
        Done = 5 => "done",
        /// Cancelled and archived.
        Cancelled = 6 => "cancelled",
    }
}

define_i16_enum! {
    /// Classification of an EA memory record.
    pub enum MemoryKind {
        /// Verified factual knowledge about a project or domain.
        Fact = 1 => "fact",
        /// User or team preference.
        Preference = 2 => "preference",
        /// Architectural or product decision record.
        Decision = 3 => "decision",
        /// Distilled lesson learned from prior runs.
        Lesson = 4 => "lesson",
        /// Architectural or security guardrail.
        Guardrail = 5 => "guardrail",
        /// Reusable procedural skill.
        Skill = 6 => "skill",
    }
}

define_i16_enum! {
    /// Lifecycle status of a cross-session or cross-pane handoff.
    pub enum HandoffStatus {
        /// Open and available for pickup.
        Open = 1 => "open",
        /// Claimed by a target session or agent.
        Claimed = 2 => "claimed",
        /// Completed by the receiving agent.
        Completed = 3 => "completed",
        /// Expired past its TTL.
        Expired = 4 => "expired",
        /// Cancelled before pickup.
        Cancelled = 5 => "cancelled",
    }
}

define_i16_enum! {
    /// Penguin Foundation v0.8 WASM bundle trust/isolation class.
    pub enum BundleClass {
        /// Class S: first-party service bundle (long-running shared process, dedicated UID).
        Service = 1 => "service",
        /// Class A: third-party / tenant app bundle (fresh Store per invocation, dedicated UID).
        App = 2 => "app",
    }
}

define_i16_enum! {
    /// Authorization / visibility scope for AA records.
    pub enum ScopeCode {
        /// Private to a single user within a tenant.
        User = 1 => "user",
        /// Scoped to a single workspace.
        Workspace = 2 => "workspace",
        /// Shared across a team / organizational unit.
        Team = 3 => "team",
        /// Shared across an entire tenant.
        Tenant = 4 => "tenant",
    }
}

define_i16_enum! {
    /// Diagnostic or rule severity level.
    pub enum SeverityCode {
        /// Informational hint.
        Info = 1 => "info",
        /// Non-blocking warning.
        Warning = 2 => "warning",
        /// Blocking error.
        Error = 3 => "error",
        /// Critical security or policy violation.
        Critical = 4 => "critical",
    }
}

define_i16_enum! {
    /// Task priority level.
    pub enum PriorityCode {
        /// Low priority.
        Low = 1 => "low",
        /// Normal priority.
        Medium = 2 => "medium",
        /// High priority.
        High = 3 => "high",
        /// Urgent / immediate priority.
        Urgent = 4 => "urgent",
    }
}

define_i16_enum! {
    /// Client harness kind invoking the assistant.
    pub enum HarnessKind {
        /// CLI wrapper.
        Cli = 1 => "cli",
        /// MCP bridge.
        Mcp = 2 => "mcp",
        /// LSP server.
        Lsp = 3 => "lsp",
        /// Hook wrapper.
        Hook = 4 => "hook",
        /// Hub API caller.
        HubApi = 5 => "hub_api",
    }
}

define_i16_enum! {
    /// Hook failure policy when the WASM host or broker is unavailable (Foundation P9).
    pub enum OnExtensionFailure {
        /// Fail closed: reject the hook/operation if extension execution fails.
        Closed = 1 => "closed",
        /// Fail open: allow the native data-plane path to continue with degraded extension output.
        Open = 2 => "open",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    macro_rules! assert_enum_round_trip {
        ($ty:ty) => {
            for &variant in <$ty>::ALL {
                let code_i16 = variant.as_i16();
                let code_i32 = variant.as_i32();
                assert_eq!(i16::from(variant), code_i16);
                assert_eq!(i32::from(variant), code_i32);
                assert_eq!(<$ty>::try_from(code_i16).unwrap(), variant);
                assert_eq!(<$ty>::try_from(code_i32).unwrap(), variant);
                assert_eq!(variant.to_string(), variant.as_str());
                assert_eq!(variant.as_str().parse::<$ty>().unwrap(), variant);
                assert_eq!(
                    format!("  {}  ", variant.as_str().to_ascii_uppercase())
                        .parse::<$ty>()
                        .unwrap(),
                    variant
                );
                let json = serde_json::to_string(&variant).unwrap();
                let decoded: $ty = serde_json::from_str(&json).unwrap();
                assert_eq!(decoded, variant);
            }

            let err_i16 = <$ty>::try_from(999_i16).unwrap_err();
            assert!(matches!(
                err_i16,
                EnumParseError::UnknownCode { value: 999, .. }
            ));
            assert!(err_i16.to_string().contains("999"));

            let err_i32_range = <$ty>::try_from(i32::MAX).unwrap_err();
            assert!(matches!(err_i32_range, EnumParseError::UnknownCode { .. }));

            let err_i32_unknown = <$ty>::try_from(999_i32).unwrap_err();
            assert!(matches!(
                err_i32_unknown,
                EnumParseError::UnknownCode { value: 999, .. }
            ));

            let err_label = "not_a_valid_variant".parse::<$ty>().unwrap_err();
            assert!(matches!(err_label, EnumParseError::UnknownLabel { .. }));
            assert!(err_label.to_string().contains("not_a_valid_variant"));
        };
    }

    #[test]
    fn round_trip_all_core_enums() {
        assert_enum_round_trip!(Mode);
        assert_enum_round_trip!(TaskStatus);
        assert_enum_round_trip!(MemoryKind);
        assert_enum_round_trip!(HandoffStatus);
        assert_enum_round_trip!(BundleClass);
        assert_enum_round_trip!(ScopeCode);
        assert_enum_round_trip!(SeverityCode);
        assert_enum_round_trip!(PriorityCode);
        assert_enum_round_trip!(HarnessKind);
        assert_enum_round_trip!(OnExtensionFailure);
    }
}
