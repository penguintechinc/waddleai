//! Strongly-typed `SMALLINT` (`i16`) integer enums for AA service tables and tool payloads.
//! Integer enum codes prevent stringly-typed drift across storage and WASM boundaries.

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
        }

        impl fmt::Display for $name {
            fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str(self.as_str())
            }
        }

        impl TryFrom<i16> for $name {
            type Error = String;

            fn try_from(value: i16) -> Result<Self, String> {
                match value {
                    $($code => Ok(Self::$variant),)+
                    _ => Err(format!("unknown {} code: {value}", stringify!($name))),
                }
            }
        }

        impl FromStr for $name {
            type Err = String;

            fn from_str(raw: &str) -> Result<Self, Self::Err> {
                let normalized = raw.trim().to_ascii_lowercase().replace('-', "_");
                match normalized.as_str() {
                    $($label => Ok(Self::$variant),)+
                    _ => Err(format!("unknown {} label: {raw:?}", stringify!($name))),
                }
            }
        }
    };
}

define_i16_enum! {
    /// Visibility and isolation scope boundary for memories and rules.
    pub enum ScopeCode {
        Global = 1 => "global",
        Tenant = 2 => "tenant",
        Team = 3 => "team",
        Workspace = 4 => "workspace",
        User = 5 => "user",
        Session = 6 => "session",
    }
}

define_i16_enum! {
    /// Functional domain classification separating EA, TPM, and DEV records.
    pub enum DomainCode {
        General = 1 => "general",
        Ea = 2 => "ea",
        Tpm = 3 => "tpm",
        Architecture = 4 => "architecture",
        Security = 5 => "security",
        Documentation = 6 => "documentation",
        Testing = 7 => "testing",
        Operations = 8 => "operations",
        Dev = 9 => "dev",
    }
}

define_i16_enum! {
    /// Lifecycle state for memories, rules, lessons, and handoffs.
    pub enum RecordStatus {
        Active = 1 => "active",
        Archived = 2 => "archived",
        Draft = 3 => "draft",
        Deprecated = 4 => "deprecated",
        Deleted = 5 => "deleted",
    }
}

define_i16_enum! {
    /// Workflow column state for Kanban tasks.
    pub enum TaskStatusCode {
        Backlog = 1 => "backlog",
        Todo = 2 => "todo",
        InProgress = 3 => "in_progress",
        Blocked = 4 => "blocked",
        InReview = 5 => "in_review",
        Done = 6 => "done",
        Cancelled = 7 => "cancelled",
    }
}

define_i16_enum! {
    /// Scheduling priority for Kanban tasks.
    pub enum PriorityCode {
        Low = 1 => "low",
        Medium = 2 => "medium",
        High = 3 => "high",
        Critical = 4 => "critical",
    }
}

define_i16_enum! {
    /// Lifecycle state for agent-to-agent handoffs.
    pub enum HandoffStatusCode {
        Open = 1 => "open",
        Claimed = 2 => "claimed",
        Completed = 3 => "completed",
        Expired = 4 => "expired",
    }
}

define_i16_enum! {
    /// Severity level for architectural rules and doc watches.
    pub enum RuleSeverityCode {
        Info = 1 => "info",
        Warning = 2 => "warning",
        Error = 3 => "error",
        Blocking = 4 => "blocking",
    }
}

define_i16_enum! {
    /// Node category in the DEV codebase graph.
    pub enum GraphNodeKind {
        Repository = 1 => "repository",
        Crate = 2 => "crate",
        Package = 3 => "package",
        Module = 4 => "module",
        Library = 5 => "library",
    }
}

define_i16_enum! {
    /// Directed edge category in the DEV codebase graph.
    pub enum GraphEdgeKind {
        Contains = 1 => "contains",
        DependsOn = 2 => "depends_on",
        UsesLibrary = 3 => "uses_library",
    }
}
