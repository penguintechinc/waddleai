//! WaddleAI OpenShell Client Module (`waddleai-openshell-client`).
//!
//! Designed to be embedded as a client module inside `penguind` (the unified
//! PenguinTech Rust endpoint daemon). This crate handles:
//!
//! 1. Fetching the tenant-scoped OpenShell bootstrap profile from WaddleAI
//!    Management (`GET /api/v1/openshell/client-profile`) using an OIDC JWT
//!    obtained from platform-secure storage (never hardcoded or stored on disk
//!    in plaintext).
//! 2. Reading, updating, and resetting the organization's full OpenShell server
//!    and policy configuration (`/api/v1/openshell/config`, `.../reset`) so
//!    operators or `penguind` admin flows can toggle any field programmatically.
//! 3. Validating gateway URLs and SPIFFE IDs, probing gateway health, and
//!    rendering local `gateway.toml` (Schema v2) & `agent-policy.yaml` (v1).

pub mod keychain;
pub mod penguind_cmd;
pub mod sandbox;

use std::time::Duration;

use reqwest::StatusCode;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use thiserror::Error;
use tracing::{debug, info, warn};
use url::Url;

const ALLOWED_GATEWAY_SCHEMES: &[&str] = &["http", "https", "grpc", "grpcs"];

/// Errors surfaced by [`OpenShellClient`]. All failure modes fail loudly;
/// auth errors (401/403) are distinct so callers never retry them blindly.
#[derive(Debug, Error)]
pub enum OpenShellError {
    #[error("invalid URL {0}: {1}")]
    InvalidUrl(String, String),

    #[error("authentication failed (HTTP {0}) — re-authenticate via OIDC")]
    AuthFailed(u16),

    #[error("OpenShell feature or client bootstrap is disabled for this organization (HTTP {0})")]
    Disabled(u16),

    #[error("unexpected management API status {status}: {body}")]
    UnexpectedStatus { status: u16, body: String },

    #[error("HTTP transport error: {0}")]
    Transport(#[from] reqwest::Error),

    #[error("invalid OpenShell profile: {0}")]
    InvalidProfile(String),

    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),

    #[error("JSON serialization error: {0}")]
    Serialization(#[from] serde_json::Error),

    #[error("invalid arguments: {0}")]
    InvalidArgs(String),
}

/// Machine-readable bootstrap profile returned by
/// `GET /api/v1/openshell/client-profile`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct OpenShellClientProfile {
    pub public_id: String,
    pub enabled: bool,
    pub gateway_url: String,
    pub spiffe_id: String,
    #[serde(default = "default_policy_name")]
    pub policy_name: String,
    #[serde(default = "default_compute_driver")]
    pub compute_driver: String,
    #[serde(default = "default_true")]
    pub enforce_waddleai_proxy: bool,
    #[serde(default)]
    pub compute: Value,
    #[serde(default)]
    pub network: Value,
    #[serde(default)]
    pub credentials: Value,
    #[serde(default)]
    pub filesystem: Value,
    #[serde(default)]
    pub display: Value,
    #[serde(default)]
    pub landlock: Value,
    #[serde(default)]
    pub safe_fetch: Value,
    #[serde(default)]
    pub sandbox_runtime: Value,
    #[serde(default)]
    pub allowed_binaries: Vec<String>,
    #[serde(default)]
    pub gateway_toml: String,
    #[serde(default)]
    pub agent_policy_yaml: String,
}

fn default_policy_name() -> String {
    "penguintech-agent-default".to_string()
}

fn default_compute_driver() -> String {
    "vm".to_string()
}

fn default_true() -> bool {
    true
}

impl OpenShellClientProfile {
    /// Validate that the profile contains a well-formed gateway URL and SPIFFE ID.
    pub fn validate(&self) -> Result<(), OpenShellError> {
        let parsed = Url::parse(&self.gateway_url).map_err(|e| {
            OpenShellError::InvalidProfile(format!("bad gateway_url '{}': {e}", self.gateway_url))
        })?;
        if !ALLOWED_GATEWAY_SCHEMES.contains(&parsed.scheme()) || parsed.host_str().is_none() {
            return Err(OpenShellError::InvalidProfile(format!(
                "unsupported gateway_url scheme '{}'",
                parsed.scheme()
            )));
        }
        if !self.spiffe_id.starts_with("spiffe://") {
            return Err(OpenShellError::InvalidProfile(format!(
                "spiffe_id must start with spiffe:// (got '{}')",
                self.spiffe_id
            )));
        }
        Ok(())
    }

    /// Return the server-rendered Schema v2 `gateway.toml`, or generate a minimal
    /// non-secret client TOML block when absent.
    pub fn render_client_toml(&self) -> String {
        if !self.gateway_toml.trim().is_empty() {
            return self.gateway_toml.clone();
        }
        format!(
            "[openshell]\nversion = 2\n\n[openshell.gateway]\ncompute_driver = {:?}\nurl = {:?}\nspiffe_id = {:?}\n",
            self.compute_driver, self.gateway_url, self.spiffe_id
        )
    }
}

/// Configuration for [`OpenShellClient`].
#[derive(Debug, Clone)]
pub struct OpenShellClientConfig {
    /// Base URL of the WaddleAI Management service (e.g. `https://waddleai.example.com`).
    pub management_base_url: String,
    /// HTTP request timeout.
    pub timeout: Duration,
}

impl OpenShellClientConfig {
    pub fn new(management_base_url: impl Into<String>) -> Self {
        Self {
            management_base_url: management_base_url.into(),
            timeout: Duration::from_secs(10),
        }
    }
}

/// Result of probing the OpenShell gateway HTTP health endpoint.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GatewayHealth {
    pub reachable: bool,
    pub status_code: u16,
}

/// Thin async client embedded in `penguind` to bootstrap, configure, and verify OpenShell.
#[derive(Debug, Clone)]
pub struct OpenShellClient {
    base_url: Url,
    http: reqwest::Client,
}

impl OpenShellClient {
    /// Construct a new client after validating the management base URL.
    pub fn new(config: OpenShellClientConfig) -> Result<Self, OpenShellError> {
        let base_url = Url::parse(&config.management_base_url).map_err(|e| {
            OpenShellError::InvalidUrl(config.management_base_url.clone(), e.to_string())
        })?;
        if base_url.scheme() != "http" && base_url.scheme() != "https" {
            return Err(OpenShellError::InvalidUrl(
                config.management_base_url,
                "management_base_url must use http or https".to_string(),
            ));
        }
        let http = reqwest::Client::builder().timeout(config.timeout).build()?;
        Ok(Self { base_url, http })
    }

    async fn handle_status(resp: reqwest::Response) -> Result<reqwest::Response, OpenShellError> {
        match resp.status() {
            s if s.is_success() => Ok(resp),
            StatusCode::UNAUTHORIZED => {
                warn!("OpenShell API request rejected: 401 unauthorized");
                Err(OpenShellError::AuthFailed(401))
            }
            StatusCode::FORBIDDEN => {
                warn!("OpenShell API request rejected: 403 forbidden/disabled");
                Err(OpenShellError::Disabled(403))
            }
            StatusCode::NOT_FOUND => {
                debug!("OpenShell feature flag is OFF on server (404)");
                Err(OpenShellError::Disabled(404))
            }
            other => {
                let status = other.as_u16();
                let body = resp.text().await.unwrap_or_default();
                Err(OpenShellError::UnexpectedStatus { status, body })
            }
        }
    }

    /// Fetch the caller's tenant-scoped OpenShell client bootstrap profile.
    pub async fn fetch_profile(
        &self,
        bearer_token: &str,
    ) -> Result<OpenShellClientProfile, OpenShellError> {
        let endpoint = self
            .base_url
            .join("/api/v1/openshell/client-profile")
            .map_err(|e| OpenShellError::InvalidUrl(self.base_url.to_string(), e.to_string()))?;

        debug!(url = %endpoint, "fetching OpenShell client bootstrap profile");
        let resp = self
            .http
            .get(endpoint)
            .bearer_auth(bearer_token)
            .send()
            .await?;
        let resp = Self::handle_status(resp).await?;
        let profile: OpenShellClientProfile = resp.json().await?;
        profile.validate()?;
        info!(
            profile_id = %profile.public_id,
            enabled = profile.enabled,
            driver = %profile.compute_driver,
            "loaded OpenShell client bootstrap profile"
        );
        Ok(profile)
    }

    /// Update any OpenShell config toggles/fields via `PUT /api/v1/openshell/config`.
    pub async fn update_config(
        &self,
        bearer_token: &str,
        patch: &Value,
    ) -> Result<Value, OpenShellError> {
        let endpoint = self
            .base_url
            .join("/api/v1/openshell/config")
            .map_err(|e| OpenShellError::InvalidUrl(self.base_url.to_string(), e.to_string()))?;
        let resp = self
            .http
            .put(endpoint)
            .bearer_auth(bearer_token)
            .json(patch)
            .send()
            .await?;
        let resp = Self::handle_status(resp).await?;
        Ok(resp.json().await?)
    }

    /// Reset organization OpenShell config to PenguinTech base defaults.
    pub async fn reset_config(&self, bearer_token: &str) -> Result<Value, OpenShellError> {
        let endpoint = self
            .base_url
            .join("/api/v1/openshell/config/reset")
            .map_err(|e| OpenShellError::InvalidUrl(self.base_url.to_string(), e.to_string()))?;
        let resp = self
            .http
            .post(endpoint)
            .bearer_auth(bearer_token)
            .send()
            .await?;
        let resp = Self::handle_status(resp).await?;
        Ok(resp.json().await?)
    }

    /// Lint an OpenShell policy YAML document via `POST /api/v1/openshell/policy/lint`.
    pub async fn lint_policy(
        &self,
        bearer_token: &str,
        policy_yaml: Option<&str>,
    ) -> Result<Value, OpenShellError> {
        let endpoint = self
            .base_url
            .join("/api/v1/openshell/policy/lint")
            .map_err(|e| OpenShellError::InvalidUrl(self.base_url.to_string(), e.to_string()))?;
        let body = match policy_yaml {
            Some(yaml) => serde_json::json!({ "policy_yaml": yaml }),
            None => serde_json::json!({}),
        };
        let resp = self
            .http
            .post(endpoint)
            .bearer_auth(bearer_token)
            .json(&body)
            .send()
            .await?;
        let resp = Self::handle_status(resp).await?;
        Ok(resp.json().await?)
    }

    /// List available OpenShell Foundation bundles via `GET /api/v1/openshell/bundles`.
    pub async fn list_bundles(&self, bearer_token: &str) -> Result<Value, OpenShellError> {
        let endpoint = self
            .base_url
            .join("/api/v1/openshell/bundles")
            .map_err(|e| OpenShellError::InvalidUrl(self.base_url.to_string(), e.to_string()))?;
        let resp = self
            .http
            .get(endpoint)
            .bearer_auth(bearer_token)
            .send()
            .await?;
        let resp = Self::handle_status(resp).await?;
        Ok(resp.json().await?)
    }

    /// Probe an HTTP/HTTPS OpenShell gateway health endpoint (`/healthz`).
    pub async fn check_gateway_health(
        &self,
        health_base_url: &str,
    ) -> Result<GatewayHealth, OpenShellError> {
        let base = Url::parse(health_base_url)
            .map_err(|e| OpenShellError::InvalidUrl(health_base_url.to_string(), e.to_string()))?;
        let endpoint = base
            .join("/healthz")
            .map_err(|e| OpenShellError::InvalidUrl(health_base_url.to_string(), e.to_string()))?;
        let resp = self.http.get(endpoint).send().await?;
        let status_code = resp.status().as_u16();
        Ok(GatewayHealth {
            reachable: resp.status().is_success(),
            status_code,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use wiremock::matchers::{header, method, path};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    fn sample_profile() -> OpenShellClientProfile {
        OpenShellClientProfile {
            public_id: "11111111-1111-4111-8111-111111111111".to_string(),
            enabled: true,
            gateway_url: "grpcs://openshell.internal:17670".to_string(),
            spiffe_id: "spiffe://penguintech.io/alpha/waddleai-openshell".to_string(),
            policy_name: "penguintech-agent-default".to_string(),
            compute_driver: "vm".to_string(),
            enforce_waddleai_proxy: true,
            compute: json!({"driver": "openshell-driver-vm", "vcpus": 4, "memory_mib": 8192}),
            network: json!({"default_egress": "deny", "audit_blocked": true}),
            credentials: json!({"mode": "proxy-inject", "allow_sandbox_env_secrets": false}),
            filesystem: json!({"workspace_rw": true, "deny_host_paths": ["~/.ssh"]}),
            display: json!({"enabled": false, "backend": "wayland", "wayland_display": "wayland-0", "x11_display": ":0"}),
            landlock: json!({"enabled": true}),
            safe_fetch: json!({"enabled": true}),
            sandbox_runtime: json!({"backend": "vm"}),
            allowed_binaries: vec!["/usr/bin/git".to_string()],
            gateway_toml:
                "[openshell]\nversion = 2\n\n[openshell.gateway]\ncompute_driver = \"vm\"\n"
                    .to_string(),
            agent_policy_yaml: "version: '1'\nname: penguintech-agent-default\n".to_string(),
        }
    }

    #[tokio::test]
    async fn fetches_and_validates_client_profile() {
        let server = MockServer::start().await;
        let expected = sample_profile();

        Mock::given(method("GET"))
            .and(path("/api/v1/openshell/client-profile"))
            .and(header("authorization", "Bearer test-jwt-token"))
            .respond_with(ResponseTemplate::new(200).set_body_json(&expected))
            .mount(&server)
            .await;

        let client = OpenShellClient::new(OpenShellClientConfig::new(server.uri())).unwrap();
        let profile = client.fetch_profile("test-jwt-token").await.unwrap();
        assert_eq!(profile, expected);
        assert!(profile.render_client_toml().contains("version = 2"));
    }

    #[tokio::test]
    async fn updates_and_resets_config() {
        let server = MockServer::start().await;
        Mock::given(method("PUT"))
            .and(path("/api/v1/openshell/config"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"enabled": true})))
            .mount(&server)
            .await;
        Mock::given(method("POST"))
            .and(path("/api/v1/openshell/config/reset"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"enabled": false})))
            .mount(&server)
            .await;

        let client = OpenShellClient::new(OpenShellClientConfig::new(server.uri())).unwrap();
        let updated = client
            .update_config("tok", &json!({"enabled": true, "compute": {"vcpus": 8}}))
            .await
            .unwrap();
        assert_eq!(updated["enabled"], true);

        let reset = client.reset_config("tok").await.unwrap();
        assert_eq!(reset["enabled"], false);
    }

    #[tokio::test]
    async fn fails_loud_on_401_and_404() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/openshell/client-profile"))
            .respond_with(ResponseTemplate::new(401))
            .mount(&server)
            .await;

        let client = OpenShellClient::new(OpenShellClientConfig::new(server.uri())).unwrap();
        assert!(matches!(
            client.fetch_profile("expired").await.unwrap_err(),
            OpenShellError::AuthFailed(401)
        ));

        let server2 = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/openshell/client-profile"))
            .respond_with(ResponseTemplate::new(404))
            .mount(&server2)
            .await;

        let client2 = OpenShellClient::new(OpenShellClientConfig::new(server2.uri())).unwrap();
        assert!(matches!(
            client2.fetch_profile("valid").await.unwrap_err(),
            OpenShellError::Disabled(404)
        ));
    }

    #[test]
    fn rejects_invalid_profile_scheme_and_spiffe_id() {
        let mut bad_url = sample_profile();
        bad_url.gateway_url = "ftp://openshell.internal:17670".to_string();
        assert!(matches!(
            bad_url.validate(),
            Err(OpenShellError::InvalidProfile(_))
        ));

        let mut bad_spiffe = sample_profile();
        bad_spiffe.spiffe_id = "http://not-a-spiffe-id".to_string();
        assert!(matches!(
            bad_spiffe.validate(),
            Err(OpenShellError::InvalidProfile(_))
        ));
    }

    #[tokio::test]
    async fn probes_gateway_health() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/healthz"))
            .respond_with(ResponseTemplate::new(200))
            .mount(&server)
            .await;

        let client = OpenShellClient::new(OpenShellClientConfig::new(server.uri())).unwrap();
        let health = client.check_gateway_health(&server.uri()).await.unwrap();
        assert!(health.reachable);
        assert_eq!(health.status_code, 200);
    }

    #[tokio::test]
    async fn lints_policy_and_lists_bundles() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/api/v1/openshell/policy/lint"))
            .respond_with(
                ResponseTemplate::new(200).set_body_json(json!({"valid": true, "findings": []})),
            )
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/api/v1/openshell/bundles"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_json(json!({"bundles": [{"name": "openshell-service"}]})),
            )
            .mount(&server)
            .await;

        let client = OpenShellClient::new(OpenShellClientConfig::new(server.uri())).unwrap();
        let lint_default = client.lint_policy("tok", None).await.unwrap();
        assert_eq!(lint_default["valid"], true);

        let lint_custom = client
            .lint_policy("tok", Some("version: '1'\n"))
            .await
            .unwrap();
        assert_eq!(lint_custom["valid"], true);

        let bundles = client.list_bundles("tok").await.unwrap();
        assert_eq!(bundles["bundles"][0]["name"], "openshell-service");
    }
}
