//! Bundle manifest SHA-256 digest verification, Ed25519 signature verification,
//! and PostHog feature-flag gating (`waddleai.service.aa` / `waddleai.app.aa`, default OFF).

use std::collections::HashMap;
use std::sync::Arc;

use aa_protocol::{BundleClass, BundleId, FlagEvaluator, TenantId};
use ed25519_dalek::{Signature, Verifier, VerifyingKey};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

/// Signed bundle manifest verified by `broker` prior to allowing execution.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BundleManifest {
    /// Bundle UUID.
    pub bundle_id: BundleId,
    /// Trust/isolation class (`BundleClass::Service` or `BundleClass::App`).
    pub bundle_class: BundleClass,
    /// Semantic version string.
    pub version: String,
    /// Expected lowercase hex SHA-256 digest of the WASM module bytes.
    pub module_digest_sha256: String,
    /// Key ID of the Ed25519 publisher/precompile verifying key.
    pub signer_kid: String,
    /// Issuance timestamp in Unix milliseconds.
    pub issued_at_unix_ms: i64,
    /// Lowercase hex-encoded 64-byte Ed25519 signature over [`Self::canonical_signing_bytes`].
    pub signature_hex: String,
}

impl BundleManifest {
    /// Produces canonical deterministic bytes covered by the Ed25519 signature.
    pub fn canonical_signing_bytes(&self) -> Vec<u8> {
        format!(
            "penguin-bundle-v1|{}|{}|{}|{}|{}|{}",
            self.bundle_id,
            self.bundle_class.as_i16(),
            self.version,
            self.module_digest_sha256.to_ascii_lowercase(),
            self.signer_kid,
            self.issued_at_unix_ms
        )
        .into_bytes()
    }
}

/// Errors returned by [`BundleVerifier`].
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum BundleError {
    /// PostHog feature flag for this bundle class is OFF (fail closed).
    #[error("feature flag disabled for bundle class {bundle_class} in tenant {tenant_id}")]
    FlagDisabled {
        /// Tenant UUID.
        tenant_id: TenantId,
        /// Bundle trust class.
        bundle_class: BundleClass,
    },
    /// Unknown Ed25519 `signer_kid`.
    #[error("unknown bundle signer key id: {0}")]
    UnknownSignerKid(String),
    /// Hex signature could not be decoded as a 64-byte Ed25519 signature.
    #[error("malformed Ed25519 signature: {0}")]
    MalformedSignature(String),
    /// Ed25519 signature verification failed.
    #[error("Ed25519 signature verification failed for bundle {0}")]
    InvalidSignature(BundleId),
    /// WASM module SHA-256 digest did not match the signed manifest.
    #[error("module SHA-256 digest mismatch: expected {expected}, actual {actual}")]
    DigestMismatch {
        /// Digest declared in manifest.
        expected: String,
        /// Computed digest of module bytes.
        actual: String,
    },
}

/// Verifies bundle manifests (Ed25519 + SHA-256) and enforces the PostHog flag gate.
pub struct BundleVerifier {
    verifying_keys: HashMap<String, VerifyingKey>,
    flags: Arc<FlagEvaluator>,
}

impl BundleVerifier {
    /// Creates a new [`BundleVerifier`] with trusted Ed25519 keys and a [`FlagEvaluator`].
    pub fn new(verifying_keys: HashMap<String, VerifyingKey>, flags: Arc<FlagEvaluator>) -> Self {
        Self {
            verifying_keys,
            flags,
        }
    }

    /// Computes lowercase hex SHA-256 digest of raw bytes.
    pub fn sha256_hex(bytes: &[u8]) -> String {
        let mut hasher = Sha256::new();
        hasher.update(bytes);
        hex::encode(hasher.finalize())
    }

    /// Checks the PostHog feature flag gate for `tenant_id` and `bundle_class`.
    /// Unseen flags default OFF and fail closed.
    pub fn check_flag_gate(
        &self,
        tenant_id: TenantId,
        bundle_class: BundleClass,
    ) -> Result<(), BundleError> {
        let enabled = match bundle_class {
            BundleClass::Service => self.flags.is_service_aa_enabled(tenant_id),
            BundleClass::App => self.flags.is_app_aa_enabled(tenant_id),
        };
        if enabled {
            Ok(())
        } else {
            Err(BundleError::FlagDisabled {
                tenant_id,
                bundle_class,
            })
        }
    }

    /// Verifies the manifest's Ed25519 signature and optionally checks `wasm_bytes` SHA-256.
    pub fn verify_manifest(
        &self,
        manifest: &BundleManifest,
        wasm_bytes: Option<&[u8]>,
    ) -> Result<(), BundleError> {
        let vk = self
            .verifying_keys
            .get(&manifest.signer_kid)
            .ok_or_else(|| BundleError::UnknownSignerKid(manifest.signer_kid.clone()))?;

        let sig_bytes = hex::decode(&manifest.signature_hex)
            .map_err(|e| BundleError::MalformedSignature(e.to_string()))?;
        let sig_arr: [u8; 64] = sig_bytes
            .try_into()
            .map_err(|_| BundleError::MalformedSignature("expected 64 bytes".to_string()))?;
        let signature = Signature::from_bytes(&sig_arr);

        let message = manifest.canonical_signing_bytes();
        vk.verify(&message, &signature)
            .map_err(|_| BundleError::InvalidSignature(manifest.bundle_id))?;

        if let Some(bytes) = wasm_bytes {
            let actual = Self::sha256_hex(bytes);
            if !actual.eq_ignore_ascii_case(&manifest.module_digest_sha256) {
                return Err(BundleError::DigestMismatch {
                    expected: manifest.module_digest_sha256.clone(),
                    actual,
                });
            }
        }

        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use aa_protocol::FLAG_SERVICE_AA;
    use ed25519_dalek::{Signer, SigningKey};

    #[test]
    fn verifies_ed25519_manifest_sha256_and_flag_gate() {
        let signing_key = SigningKey::from_bytes(&[7u8; 32]);
        let verifying_key = signing_key.verifying_key();
        let mut keys = HashMap::new();
        keys.insert("kid-1".to_string(), verifying_key);

        let flags = Arc::new(FlagEvaluator::new());
        let verifier = BundleVerifier::new(keys, Arc::clone(&flags));

        let wasm = b"\x00asm\x01\x00\x00\x00";
        let digest = BundleVerifier::sha256_hex(wasm);
        let mut manifest = BundleManifest {
            bundle_id: BundleId::new_v4(),
            bundle_class: BundleClass::Service,
            version: "0.1.0".to_string(),
            module_digest_sha256: digest,
            signer_kid: "kid-1".to_string(),
            issued_at_unix_ms: 1_700_000_000_000,
            signature_hex: String::new(),
        };
        let sig = signing_key.sign(&manifest.canonical_signing_bytes());
        manifest.signature_hex = hex::encode(sig.to_bytes());

        // Valid manifest + valid bytes pass.
        verifier.verify_manifest(&manifest, Some(wasm)).unwrap();

        // Tampered bytes fail digest check.
        assert!(matches!(
            verifier.verify_manifest(&manifest, Some(b"tampered")),
            Err(BundleError::DigestMismatch { .. })
        ));

        // PostHog flag defaults OFF -> fails closed.
        let tenant = TenantId::new_v4();
        assert!(matches!(
            verifier.check_flag_gate(tenant, BundleClass::Service),
            Err(BundleError::FlagDisabled { .. })
        ));

        flags.set_for_tenant(tenant, FLAG_SERVICE_AA, true);
        verifier
            .check_flag_gate(tenant, BundleClass::Service)
            .unwrap();

        // App bundle class flag defaults OFF, then passes when enabled.
        assert!(matches!(
            verifier.check_flag_gate(tenant, BundleClass::App),
            Err(BundleError::FlagDisabled {
                bundle_class: BundleClass::App,
                ..
            })
        ));
        flags.set_for_tenant(tenant, aa_protocol::FLAG_APP_AA, true);
        verifier.check_flag_gate(tenant, BundleClass::App).unwrap();

        // Verify manifest without wasm_bytes check.
        verifier.verify_manifest(&manifest, None).unwrap();

        // Unknown signer_kid fails.
        let mut unknown_kid = manifest.clone();
        unknown_kid.signer_kid = "kid-unknown".to_string();
        assert!(matches!(
            verifier.verify_manifest(&unknown_kid, None),
            Err(BundleError::UnknownSignerKid(ref k)) if k == "kid-unknown"
        ));

        // Malformed hex signature fails.
        let mut bad_hex = manifest.clone();
        bad_hex.signature_hex = "not-valid-hex!".to_string();
        assert!(matches!(
            verifier.verify_manifest(&bad_hex, None),
            Err(BundleError::MalformedSignature(_))
        ));

        // Wrong length signature fails.
        let mut short_sig = manifest.clone();
        short_sig.signature_hex = hex::encode([0u8; 32]);
        assert!(matches!(
            verifier.verify_manifest(&short_sig, None),
            Err(BundleError::MalformedSignature(_))
        ));

        // Valid 64-byte hex that does not verify fails with InvalidSignature.
        let mut wrong_sig = manifest.clone();
        wrong_sig.signature_hex = hex::encode([0u8; 64]);
        assert!(matches!(
            verifier.verify_manifest(&wrong_sig, None),
            Err(BundleError::InvalidSignature(id)) if id == manifest.bundle_id
        ));
    }
}
