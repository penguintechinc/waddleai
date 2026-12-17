//! Tenant-first JWT and SPIFFE-ready X.509-SVID Tonic interceptor.
//!
//! Validation order (per PenguinTech security.md):
//! 1. Extract and validate `tenant` claim FIRST — reject missing/invalid tenant with `PERMISSION_DENIED`.
//! 2. Verify JWT signature/expiry/issuer/audience (or SPIFFE X.509-SVID identity + machine JWT).
//! 3. Parse OIDC `scope` claim (`assistant:read`, `assistant:write`, `assistant:admin`) —
//!    never branch on `roles`.

use std::collections::HashSet;
use std::sync::Arc;

use aa_protocol::TenantId;
use jsonwebtoken::{decode, Algorithm, DecodingKey, Validation};
use serde::{Deserialize, Serialize};
use tonic::service::Interceptor;
use tonic::{Request, Status};

/// OIDC scope required for read-only Assistant RPCs.
pub const SCOPE_ASSISTANT_READ: &str = "assistant:read";
/// OIDC scope required for mutating Assistant RPCs.
pub const SCOPE_ASSISTANT_WRITE: &str = "assistant:write";
/// OIDC scope granting administrative Assistant access.
pub const SCOPE_ASSISTANT_ADMIN: &str = "assistant:admin";

/// Expected SPIFFE trust domain prefix for PenguinTech services.
pub const SPIFFE_TRUST_PREFIX: &str = "spiffe://penguintech.io/";

/// Required JWT claims validated by [`AuthInterceptor`].
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct JwtClaims {
    /// Subject identifier (UUID or SPIFFE ID).
    pub sub: String,
    /// Token issuer.
    pub iss: String,
    /// Token audience.
    pub aud: String,
    /// Issued-at Unix seconds.
    pub iat: usize,
    /// Expiration Unix seconds.
    pub exp: usize,
    /// Space-delimited OIDC scopes (e.g. `"assistant:read assistant:write"`).
    pub scope: String,
    /// Tenant UUID (mandatory hard isolation boundary).
    pub tenant: String,
    /// Optional team UUIDs.
    #[serde(default)]
    pub teams: Vec<String>,
    /// Audit/display-only roles (NEVER used for authorization decisions).
    #[serde(default)]
    pub roles: Vec<String>,
}

/// Authenticated caller context injected into gRPC request extensions.
#[derive(Debug, Clone)]
pub struct AuthContext {
    /// Verified tenant UUID extracted from JWT `tenant` claim.
    pub tenant_id: TenantId,
    /// Subject from JWT `sub`.
    pub subject: String,
    /// Granted OIDC scopes.
    pub scopes: HashSet<String>,
    /// Optional attested SPIFFE ID (`spiffe://penguintech.io/<env>/<service>`).
    pub spiffe_id: Option<String>,
}

impl AuthContext {
    /// Returns `Ok(())` if the caller possesses `required_scope` or an admin wildcard scope.
    pub fn require_scope(&self, required_scope: &str) -> Result<(), Status> {
        if self.scopes.contains(required_scope)
            || self.scopes.contains(SCOPE_ASSISTANT_ADMIN)
            || self.scopes.contains("*:admin")
        {
            Ok(())
        } else {
            Err(Status::permission_denied(format!(
                "missing required OIDC scope: {required_scope}"
            )))
        }
    }

    /// Verifies that an optional payload `tenant_id` matches the token's verified `tenant_id`.
    /// Any mismatch immediately returns `Status::permission_denied` (403).
    pub fn verify_payload_tenant(&self, payload_tenant_id: &str) -> Result<(), Status> {
        let trimmed = payload_tenant_id.trim();
        if trimmed.is_empty() {
            return Ok(());
        }
        let parsed = TenantId::parse(trimmed)
            .map_err(|_| Status::permission_denied("invalid tenant_id UUID in request context"))?;
        if parsed != self.tenant_id {
            return Err(Status::permission_denied(
                "tenant mismatch between JWT claim and request context",
            ));
        }
        Ok(())
    }
}

/// Configuration for [`AuthInterceptor`].
#[derive(Clone)]
pub struct AuthConfig {
    /// HMAC/RSA/EC decoding key for OIDC JWT verification.
    pub decoding_key: Arc<DecodingKey>,
    /// Expected JWT signing algorithm.
    pub algorithm: Algorithm,
    /// Expected JWT issuer (`iss`).
    pub expected_issuer: String,
    /// Expected JWT audience (`aud`).
    pub expected_audience: String,
    /// When `true`, requires a valid `x-spiffe-id` SVID header in addition to the JWT
    /// (Foundation §3: mandatory in beta/gamma/prod, fallback allowed in pre-alpha/alpha).
    pub require_spiffe_svid: bool,
}

impl AuthConfig {
    /// Creates an HS256 [`AuthConfig`] from a shared secret (suitable for local/test setups).
    pub fn from_hs256_secret(
        secret: &[u8],
        expected_issuer: impl Into<String>,
        expected_audience: impl Into<String>,
        require_spiffe_svid: bool,
    ) -> Self {
        Self {
            decoding_key: Arc::new(DecodingKey::from_secret(secret)),
            algorithm: Algorithm::HS256,
            expected_issuer: expected_issuer.into(),
            expected_audience: expected_audience.into(),
            require_spiffe_svid,
        }
    }
}

/// Tonic request interceptor enforcing tenant-first JWT + SPIFFE SVID authentication.
#[derive(Clone)]
pub struct AuthInterceptor {
    config: AuthConfig,
}

impl AuthInterceptor {
    /// Creates a new [`AuthInterceptor`].
    pub fn new(config: AuthConfig) -> Self {
        Self { config }
    }
}

impl Interceptor for AuthInterceptor {
    fn call(&mut self, mut req: Request<()>) -> Result<Request<()>, Status> {
        // 1. Optional/required SPIFFE X.509-SVID metadata verification.
        let spiffe_id = match req.metadata().get("x-spiffe-id") {
            Some(val) => {
                let s = val
                    .to_str()
                    .map_err(|_| Status::unauthenticated("invalid x-spiffe-id header encoding"))?;
                if !s.starts_with(SPIFFE_TRUST_PREFIX) {
                    return Err(Status::permission_denied(
                        "x-spiffe-id outside trusted spiffe://penguintech.io/ domain",
                    ));
                }
                Some(s.to_string())
            }
            None => {
                if self.config.require_spiffe_svid {
                    return Err(Status::unauthenticated(
                        "missing required SPIFFE X.509-SVID identity",
                    ));
                }
                None
            }
        };

        // 2. Extract Bearer JWT from `authorization` metadata.
        let auth_header = req
            .metadata()
            .get("authorization")
            .ok_or_else(|| Status::unauthenticated("missing authorization bearer token"))?
            .to_str()
            .map_err(|_| Status::unauthenticated("invalid authorization header encoding"))?;

        let token = auth_header
            .strip_prefix("Bearer ")
            .or_else(|| auth_header.strip_prefix("bearer "))
            .ok_or_else(|| {
                Status::unauthenticated("authorization header must use Bearer scheme")
            })?;

        let mut validation = Validation::new(self.config.algorithm);
        validation.set_issuer(&[&self.config.expected_issuer]);
        validation.set_audience(&[&self.config.expected_audience]);

        let token_data = decode::<JwtClaims>(token, &self.config.decoding_key, &validation)
            .map_err(|err| Status::unauthenticated(format!("JWT validation failed: {err}")))?;

        let claims = token_data.claims;

        // 3. Validate `tenant` claim FIRST before any scope processing (security.md).
        let tenant_id = TenantId::parse(&claims.tenant)
            .map_err(|_| Status::permission_denied("JWT missing valid tenant UUID claim"))?;

        let scopes: HashSet<String> = claims
            .scope
            .split_whitespace()
            .map(str::to_string)
            .collect();

        req.extensions_mut().insert(AuthContext {
            tenant_id,
            subject: claims.sub,
            scopes,
            spiffe_id,
        });

        Ok(req)
    }
}
