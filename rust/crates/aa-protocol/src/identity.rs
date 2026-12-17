//! Strongly-typed UUID `public_id` newtypes used across API, gRPC, UDS, and
//! storage boundaries (never raw strings as PK/FK or cross-boundary IDs).

use std::fmt;
use std::str::FromStr;

use serde::{Deserialize, Serialize};
use uuid::Uuid;

/// Error returned when parsing a UUID public identifier fails.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum EntityIdError {
    /// Supplied string was empty where a UUID was required.
    #[error("missing required {kind} UUID")]
    Missing {
        /// Logical entity identifier type name.
        kind: &'static str,
    },
    /// Supplied string was not a valid UUID.
    #[error("invalid {kind} UUID {value:?}: {reason}")]
    Invalid {
        /// Logical entity identifier type name.
        kind: &'static str,
        /// Raw input string.
        value: String,
        /// Underlying UUID parse error message.
        reason: String,
    },
}

macro_rules! define_uuid_id {
    (
        $(#[$meta:meta])*
        pub struct $name:ident($kind_label:literal);
    ) => {
        $(#[$meta])*
        #[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
        #[serde(transparent)]
        pub struct $name(Uuid);

        impl $name {
            /// Generates a new random UUIDv4 identifier.
            pub fn new_v4() -> Self {
                Self(Uuid::new_v4())
            }

            /// Wraps an existing [`Uuid`].
            pub const fn from_uuid(id: Uuid) -> Self {
                Self(id)
            }

            /// Returns the underlying [`Uuid`].
            pub const fn as_uuid(self) -> Uuid {
                self.0
            }

            /// Parses a non-empty UUID string into this typed identifier.
            pub fn parse(raw: &str) -> Result<Self, EntityIdError> {
                let trimmed = raw.trim();
                if trimmed.is_empty() {
                    return Err(EntityIdError::Missing { kind: $kind_label });
                }
                Uuid::parse_str(trimmed)
                    .map(Self)
                    .map_err(|err| EntityIdError::Invalid {
                        kind: $kind_label,
                        value: raw.to_string(),
                        reason: err.to_string(),
                    })
            }
        }

        impl fmt::Display for $name {
            fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                self.0.fmt(f)
            }
        }

        impl From<Uuid> for $name {
            fn from(id: Uuid) -> Self {
                Self(id)
            }
        }

        impl From<$name> for Uuid {
            fn from(id: $name) -> Self {
                id.0
            }
        }

        impl FromStr for $name {
            type Err = EntityIdError;

            fn from_str(s: &str) -> Result<Self, Self::Err> {
                Self::parse(s)
            }
        }
    };
}

define_uuid_id! {
    /// Generic entity `public_id` UUID exposed across API/gRPC boundaries.
    pub struct PublicId("public_id");
}

define_uuid_id! {
    /// Tenant `public_id` UUID (hard isolation boundary on every query and call).
    pub struct TenantId("tenant_id");
}

define_uuid_id! {
    /// Team / Organizational Unit `public_id` UUID.
    pub struct TeamId("team_id");
}

define_uuid_id! {
    /// Workspace `public_id` UUID.
    pub struct WorkspaceId("workspace_id");
}

define_uuid_id! {
    /// Tokenized user `public_id` UUID (no raw PII crosses outside the API boundary).
    pub struct UserId("user_id");
}

define_uuid_id! {
    /// WASM bundle `public_id` UUID.
    pub struct BundleId("bundle_id");
}

#[cfg(test)]
mod tests {
    use super::*;

    macro_rules! assert_uuid_id_round_trip {
        ($ty:ty, $kind:literal) => {
            let raw_uuid = Uuid::new_v4();
            let id = <$ty>::from_uuid(raw_uuid);
            assert_eq!(id.as_uuid(), raw_uuid);
            assert_eq!(<$ty>::from(raw_uuid), id);
            assert_eq!(Uuid::from(id), raw_uuid);

            let generated = <$ty>::new_v4();
            let rendered = generated.to_string();
            assert_eq!(<$ty>::parse(&rendered).unwrap(), generated);
            assert_eq!(format!("  {rendered}  ").parse::<$ty>().unwrap(), generated);

            let missing = <$ty>::parse("   ").unwrap_err();
            assert_eq!(missing, EntityIdError::Missing { kind: $kind });
            assert!(missing.to_string().contains($kind));

            let invalid = <$ty>::parse("not-a-uuid").unwrap_err();
            assert!(matches!(
                invalid,
                EntityIdError::Invalid { kind: $kind, .. }
            ));
            assert!(invalid.to_string().contains("not-a-uuid"));
        };
    }

    #[test]
    fn parses_and_rejects_uuids() {
        assert_uuid_id_round_trip!(PublicId, "public_id");
        assert_uuid_id_round_trip!(TenantId, "tenant_id");
        assert_uuid_id_round_trip!(TeamId, "team_id");
        assert_uuid_id_round_trip!(WorkspaceId, "workspace_id");
        assert_uuid_id_round_trip!(UserId, "user_id");
        assert_uuid_id_round_trip!(BundleId, "bundle_id");
    }
}
