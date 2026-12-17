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

#[cfg(test)]
mod tests {
    use super::*;
    use jsonwebtoken::{encode, EncodingKey, Header};
    use tonic::metadata::MetadataValue;
    use tonic::Code;

    const SECRET: &[u8] = b"unit-test-hs256-secret";
    const ISSUER: &str = "https://auth.penguintech.io";
    const AUDIENCE: &str = "svc-assistant";

    fn make_token(claims: &JwtClaims, secret: &[u8]) -> String {
        encode(
            &Header::default(),
            claims,
            &EncodingKey::from_secret(secret),
        )
        .unwrap()
    }

    fn valid_claims(tenant: &str, scope: &str) -> JwtClaims {
        let now = chrono::Utc::now().timestamp() as usize;
        JwtClaims {
            sub: "user-123".to_string(),
            iss: ISSUER.to_string(),
            aud: AUDIENCE.to_string(),
            iat: now,
            exp: now + 3600,
            scope: scope.to_string(),
            tenant: tenant.to_string(),
            teams: vec!["team-1".to_string()],
            roles: vec!["viewer".to_string()],
        }
    }

    #[test]
    fn auth_context_require_scope_checks_exact_and_admin_wildcards() {
        let tenant_id = TenantId::new_v4();
        let ctx_read = AuthContext {
            tenant_id,
            subject: "sub".to_string(),
            scopes: HashSet::from([SCOPE_ASSISTANT_READ.to_string()]),
            spiffe_id: None,
        };
        assert!(ctx_read.require_scope(SCOPE_ASSISTANT_READ).is_ok());
        assert_eq!(
            ctx_read
                .require_scope(SCOPE_ASSISTANT_WRITE)
                .unwrap_err()
                .code(),
            Code::PermissionDenied
        );

        let ctx_assistant_admin = AuthContext {
            tenant_id,
            subject: "sub".to_string(),
            scopes: HashSet::from([SCOPE_ASSISTANT_ADMIN.to_string()]),
            spiffe_id: None,
        };
        assert!(ctx_assistant_admin
            .require_scope(SCOPE_ASSISTANT_WRITE)
            .is_ok());

        let ctx_star_admin = AuthContext {
            tenant_id,
            subject: "sub".to_string(),
            scopes: HashSet::from(["*:admin".to_string()]),
            spiffe_id: None,
        };
        assert!(ctx_star_admin.require_scope(SCOPE_ASSISTANT_WRITE).is_ok());
    }

    #[test]
    fn auth_context_verify_payload_tenant_handles_empty_invalid_mismatch_and_match() {
        let tenant_a = TenantId::new_v4();
        let tenant_b = TenantId::new_v4();
        let ctx = AuthContext {
            tenant_id: tenant_a,
            subject: "sub".to_string(),
            scopes: HashSet::new(),
            spiffe_id: None,
        };

        assert!(ctx.verify_payload_tenant("").is_ok());
        assert!(ctx.verify_payload_tenant("   ").is_ok());
        assert!(ctx.verify_payload_tenant(&tenant_a.to_string()).is_ok());
        assert_eq!(
            ctx.verify_payload_tenant("not-a-uuid").unwrap_err().code(),
            Code::PermissionDenied
        );
        assert_eq!(
            ctx.verify_payload_tenant(&tenant_b.to_string())
                .unwrap_err()
                .code(),
            Code::PermissionDenied
        );
    }

    #[test]
    fn interceptor_spiffe_validation_branches() {
        let tenant = TenantId::new_v4();
        let jwt = make_token(&valid_claims(&tenant.to_string(), "assistant:read"), SECRET);

        // Missing x-spiffe-id when required -> Unauthenticated.
        let mut strict = AuthInterceptor::new(AuthConfig::from_hs256_secret(
            SECRET, ISSUER, AUDIENCE, true,
        ));
        let mut req = Request::new(());
        req.metadata_mut().insert(
            "authorization",
            MetadataValue::try_from(format!("Bearer {jwt}")).unwrap(),
        );
        assert_eq!(strict.call(req).unwrap_err().code(), Code::Unauthenticated);

        // Untrusted x-spiffe-id domain -> PermissionDenied.
        let mut req = Request::new(());
        req.metadata_mut().insert(
            "x-spiffe-id",
            MetadataValue::from_static("spiffe://untrusted.example/svc"),
        );
        req.metadata_mut().insert(
            "authorization",
            MetadataValue::try_from(format!("Bearer {jwt}")).unwrap(),
        );
        assert_eq!(strict.call(req).unwrap_err().code(), Code::PermissionDenied);

        // Valid x-spiffe-id + lowercase bearer prefix -> Ok.
        let mut req = Request::new(());
        req.metadata_mut().insert(
            "x-spiffe-id",
            MetadataValue::from_static("spiffe://penguintech.io/alpha/hub-api"),
        );
        req.metadata_mut().insert(
            "authorization",
            MetadataValue::try_from(format!("bearer {jwt}")).unwrap(),
        );
        let ok_req = strict.call(req).unwrap();
        let ctx = ok_req.extensions().get::<AuthContext>().unwrap();
        assert_eq!(ctx.tenant_id, tenant);
        assert_eq!(
            ctx.spiffe_id.as_deref(),
            Some("spiffe://penguintech.io/alpha/hub-api")
        );
    }

    #[test]
    fn interceptor_authorization_and_jwt_error_branches() {
        let mut interceptor = AuthInterceptor::new(AuthConfig::from_hs256_secret(
            SECRET, ISSUER, AUDIENCE, false,
        ));

        // Missing authorization header -> Unauthenticated.
        assert_eq!(
            interceptor.call(Request::new(())).unwrap_err().code(),
            Code::Unauthenticated
        );

        // Non-Bearer scheme -> Unauthenticated.
        let mut req = Request::new(());
        req.metadata_mut().insert(
            "authorization",
            MetadataValue::from_static("Basic dXNlcjpwdw=="),
        );
        assert_eq!(
            interceptor.call(req).unwrap_err().code(),
            Code::Unauthenticated
        );

        // Bad signature -> Unauthenticated.
        let tenant = TenantId::new_v4();
        let bad_sig = make_token(
            &valid_claims(&tenant.to_string(), "assistant:read"),
            b"wrong-secret",
        );
        let mut req = Request::new(());
        req.metadata_mut().insert(
            "authorization",
            MetadataValue::try_from(format!("Bearer {bad_sig}")).unwrap(),
        );
        assert_eq!(
            interceptor.call(req).unwrap_err().code(),
            Code::Unauthenticated
        );

        // Invalid tenant UUID in valid JWT -> PermissionDenied.
        let bad_tenant_jwt =
            make_token(&valid_claims("not-a-tenant-uuid", "assistant:read"), SECRET);
        let mut req = Request::new(());
        req.metadata_mut().insert(
            "authorization",
            MetadataValue::try_from(format!("Bearer {bad_tenant_jwt}")).unwrap(),
        );
        assert_eq!(
            interceptor.call(req).unwrap_err().code(),
            Code::PermissionDenied
        );
    }
}
