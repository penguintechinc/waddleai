//! Strongly-typed `SMALLINT` (`i16`) integer enums for OpenShell service tables and tool payloads.
//! Integer enum codes match `proto/waddleai/openshell/v1/openshell.proto` (`UNSPECIFIED = 0`).

use serde::{Deserialize, Serialize};
use std::fmt;
use std::str::FromStr;

macro_rules! define_i16_enum {
    (
        $(#[$meta:meta])*
        pub enum $name:ident {
            $(
                $(#[$vmeta:meta])*
                $variant:ident = $code:expr => $label:expr
            ),+ $(,)?
        }
    ) => {
        $(#[$meta])*
        #[repr(i16)]
        #[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
        #[serde(rename_all = "snake_case")]
        pub enum $name {
            $(
                $(#[$vmeta])*
                $variant = $code,
            )+
        }

        impl $name {
            /// Returns the stable `SMALLINT` (`i16`) database and wire code.
            pub const fn as_i16(self) -> i16 {
                self as i16
            }

            /// Returns the canonical snake_case label for display and diagnostics.
            pub const fn as_str(self) -> &'static str {
                match self {
                    $(Self::$variant => $label,)+
                }
            }

            /// Parses a stable `SMALLINT` (`i16`) code into this enum variant.
            pub fn from_i16(value: i16) -> Result<Self, String> {
                match value {
                    $($code => Ok(Self::$variant),)+
                    _ => Err(format!("unknown {} code: {value}", stringify!($name))),
                }
            }

            /// Parses a case-insensitive label (normalizing `-` to `_`) into this enum variant.
            pub fn from_label(raw: &str) -> Result<Self, String> {
                let normalized = raw.trim().to_ascii_lowercase().replace('-', "_");
                match normalized.as_str() {
                    $($label => Ok(Self::$variant),)+
                    _ => Err(format!("unknown {} label: {raw:?}", stringify!($name))),
                }
            }
        }

        impl fmt::Display for $name {
            fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str(self.as_str())
            }
        }

        impl TryFrom<i16> for $name {
            type Error = String;

            fn try_from(value: i16) -> Result<Self, String> {
                Self::from_i16(value)
            }
        }

        impl FromStr for $name {
            type Err = String;

            fn from_str(raw: &str) -> Result<Self, Self::Err> {
                Self::from_label(raw)
            }
        }
    };
}

define_i16_enum! {
    /// Lifecycle status code for a registered OpenShell sandbox.
    pub enum SandboxStatus {
        Pending = 1 => "pending",
        Active = 2 => "active",
        Idle = 3 => "idle",
        Terminating = 4 => "terminating",
        Terminated = 5 => "terminated",
        Failed = 6 => "failed",
    }
}

define_i16_enum! {
    /// Agent CLI harness classification hosted inside an OpenShell sandbox.
    pub enum AgentKindCode {
        Claude = 1 => "claude",
        Codex = 2 => "codex",
        Agy = 3 => "agy",
        Opencode = 4 => "opencode",
        Custom = 5 => "custom",
    }
}

define_i16_enum! {
    /// Compute driver code selected for OpenShell sandboxes.
    pub enum ComputeDriverCode {
        Vm = 1 => "vm",
        KataClh = 2 => "kata_clh",
        Docker = 3 => "docker",
        Podman = 4 => "podman",
    }
}

define_i16_enum! {
    /// Verdict code returned by egress policy evaluation and safe-fetch inspection.
    pub enum EgressVerdictCode {
        AllowDirect = 1 => "allow_direct",
        AllowSafeFetch = 2 => "allow_safe_fetch",
        DenyPolicy = 3 => "deny_policy",
        DenySsrf = 4 => "deny_ssrf",
        DenyPromptInjection = 5 => "deny_prompt_injection",
    }
}

define_i16_enum! {
    /// Landlock compatibility mode emitted into OpenShell Policy Schema v1.
    pub enum LandlockCompatCode {
        BestEffort = 1 => "best_effort",
        HardRequirement = 2 => "hard_requirement",
        Disabled = 3 => "disabled",
    }
}
