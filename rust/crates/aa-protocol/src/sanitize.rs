//! Secret and PII sanitization utilities applied before writing logs,
//! OpenTelemetry attributes, or cross-boundary memories.

use std::borrow::Cow;
use std::sync::LazyLock;

use regex::Regex;

/// Substrings marking structured attribute keys whose values must always be masked.
const SENSITIVE_KEY_MARKERS: [&str; 10] = [
    "password",
    "passwd",
    "token",
    "api_key",
    "apikey",
    "secret",
    "authorization",
    "credential",
    "private_key",
    "connection_string",
];

struct CompiledSanitizeRules {
    pem_private_key: Regex,
    url_credentials: Regex,
    bearer_token: Regex,
    jwt_compact: Regex,
    github_pat: Regex,
    github_classic: Regex,
    google_api_key: Regex,
    slack_token: Regex,
    sk_secret_key: Regex,
    email: Regex,
    phone_formatted: Regex,
    phone_e164: Regex,
}

static RULES: LazyLock<CompiledSanitizeRules> = LazyLock::new(|| CompiledSanitizeRules {
    pem_private_key: compile_static_regex(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    ),
    url_credentials: compile_static_regex(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s:@/]+):([^\s@/]+)@"),
    bearer_token: compile_static_regex(r"(?i)\bbearer\s+[A-Za-z0-9\-._~+/]+=*"),
    jwt_compact: compile_static_regex(
        r"\beyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)?\b",
    ),
    github_pat: compile_static_regex(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    github_classic: compile_static_regex(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    google_api_key: compile_static_regex(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    slack_token: compile_static_regex(r"\bxox[bpares]-[0-9A-Za-z-]{10,}\b"),
    sk_secret_key: compile_static_regex(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    email: compile_static_regex(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
    phone_formatted: compile_static_regex(
        r"(?:^|[^A-Za-z0-9_-])(?:\+\d{1,3}[-.\s])?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}\b",
    ),
    phone_e164: compile_static_regex(r"(?:^|[^A-Za-z0-9_.-])\+[1-9]\d{6,14}\b"),
});

fn compile_static_regex(pattern: &str) -> Regex {
    Regex::new(pattern).expect("built-in sanitization regex must be valid")
}

/// Configuration flags controlling which classes [`PiiSanitizer`] redacts.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SanitizeOptions {
    /// Redacts API keys, tokens, JWTs, PEM private keys, and URL credentials.
    pub redact_secrets: bool,
    /// Redacts email addresses.
    pub redact_emails: bool,
    /// Redacts formatted and E.164 phone numbers.
    pub redact_phones: bool,
}

impl Default for SanitizeOptions {
    fn default() -> Self {
        Self {
            redact_secrets: true,
            redact_emails: true,
            redact_phones: true,
        }
    }
}

/// Redacts secrets and PII from free-form text and structured key-value attributes.
#[derive(Debug, Clone, Copy, Default)]
pub struct PiiSanitizer {
    options: SanitizeOptions,
}

impl PiiSanitizer {
    /// Creates a [`PiiSanitizer`] with all redactions enabled.
    pub const fn new() -> Self {
        Self {
            options: SanitizeOptions {
                redact_secrets: true,
                redact_emails: true,
                redact_phones: true,
            },
        }
    }

    /// Creates a [`PiiSanitizer`] using custom [`SanitizeOptions`].
    pub const fn with_options(options: SanitizeOptions) -> Self {
        Self { options }
    }

    /// Returns `true` if an attribute key name indicates a secret/credential field.
    pub fn is_sensitive_key(key: &str) -> bool {
        let lower = key.to_ascii_lowercase();
        SENSITIVE_KEY_MARKERS
            .iter()
            .any(|marker| lower.contains(marker))
    }

    /// Masks a token/secret value while preserving only the last 4 characters when long enough.
    pub fn mask_secret(value: &str) -> String {
        let len = value.len();
        if len <= 8 {
            "[REDACTED]".to_string()
        } else {
            let suffix = &value[len - 4..];
            format!("****{suffix}")
        }
    }

    /// Sanitizes free-form text, returning the redacted text and whether any
    /// redaction occurred.
    pub fn sanitize_text(&self, input: &str) -> (String, bool) {
        let mut current: Cow<'_, str> = Cow::Borrowed(input);
        let mut modified = false;

        if self.options.redact_secrets {
            for (re, replacement) in [
                (&RULES.pem_private_key, "[REDACTED_PRIVATE_KEY]"),
                (&RULES.url_credentials, "${1}[REDACTED]@"),
                (&RULES.bearer_token, "Bearer [REDACTED_TOKEN]"),
                (&RULES.jwt_compact, "[REDACTED_JWT]"),
                (&RULES.github_pat, "[REDACTED_GITHUB_TOKEN]"),
                (&RULES.github_classic, "[REDACTED_GITHUB_TOKEN]"),
                (&RULES.google_api_key, "[REDACTED_API_KEY]"),
                (&RULES.slack_token, "[REDACTED_SLACK_TOKEN]"),
                (&RULES.sk_secret_key, "[REDACTED_API_KEY]"),
            ] {
                if let Cow::Owned(next) = re.replace_all(&current, replacement) {
                    current = Cow::Owned(next);
                    modified = true;
                }
            }
        }

        if self.options.redact_emails {
            if let Cow::Owned(next) = RULES.email.replace_all(&current, "[REDACTED_EMAIL]") {
                current = Cow::Owned(next);
                modified = true;
            }
        }

        if self.options.redact_phones {
            for re in [&RULES.phone_formatted, &RULES.phone_e164] {
                if let Cow::Owned(next) = re.replace_all(&current, " [REDACTED_PHONE]") {
                    current = Cow::Owned(next);
                    modified = true;
                }
            }
        }

        (current.into_owned(), modified)
    }

    /// Sanitizes a key/value attribute pair. Sensitive keys are fully masked.
    pub fn sanitize_attribute(&self, key: &str, value: &str) -> (String, bool) {
        if self.options.redact_secrets && Self::is_sensitive_key(key) {
            return (Self::mask_secret(value), true);
        }
        self.sanitize_text(value)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redacts_secrets_emails_and_phones() {
        let sanitizer = PiiSanitizer::new();
        let raw = "Contact alice@example.com or +1-555-867-5309 with sk-proj-abcdefghijklmnop1234";
        let (clean, changed) = sanitizer.sanitize_text(raw);
        assert!(changed);
        assert!(!clean.contains("alice@example.com"));
        assert!(!clean.contains("555-867-5309"));
        assert!(!clean.contains("sk-proj-"));
        assert!(clean.contains("[REDACTED_EMAIL]"));
        assert!(clean.contains("[REDACTED_API_KEY]"));
    }

    #[test]
    fn masks_sensitive_attribute_keys() {
        let sanitizer = PiiSanitizer::new();
        let (val, changed) = sanitizer.sanitize_attribute("api_key", "tok_supersecret1234");
        assert!(changed);
        assert_eq!(val, "****1234");

        let (short_val, short_changed) = sanitizer.sanitize_attribute("password", "short");
        assert!(short_changed);
        assert_eq!(short_val, "[REDACTED]");

        let (plain_val, plain_changed) = sanitizer.sanitize_attribute("component", "broker");
        assert!(!plain_changed);
        assert_eq!(plain_val, "broker");

        let (email_attr, email_changed) =
            sanitizer.sanitize_attribute("note", "owner is bob@example.org");
        assert!(email_changed);
        assert_eq!(email_attr, "owner is [REDACTED_EMAIL]");
    }

    #[test]
    fn respects_sanitize_options_and_covers_all_patterns() {
        let default_san = PiiSanitizer::default();
        let pem_begin = ["-----BEGIN", " RSA PRIVATE KEY-----"].join("");
        let pem_end = ["-----END", " RSA PRIVATE KEY-----"].join("");
        let fake_jwt = [
            "eyJ",
            "hbGciOiJIUzI1NiJ9.",
            "eyJzdWIiOiIxMjM0NTY3OCJ9.",
            "sig12345678",
        ]
        .join("");
        let sample = format!(
            "{pem_begin}\nabc\n{pem_end} postgres://alice:hunter2@db.local/app Bearer abcdef123456 {fake_jwt} github_pat_1234567890abcdefghij123 ghp_1234567890abcdefghij1234 AIzaSyD-1234567890abcdefghijk xoxb-1234567890-abcdef call +14155552671"
        );
        let (clean, changed) = default_san.sanitize_text(&sample);
        assert!(changed);
        assert!(clean.contains("[REDACTED_PRIVATE_KEY]"));
        assert!(clean.contains("postgres://[REDACTED]@db.local/app"));
        assert!(clean.contains("Bearer [REDACTED_TOKEN]"));
        assert!(clean.contains("[REDACTED_JWT]"));
        assert!(clean.contains("[REDACTED_GITHUB_TOKEN]"));
        assert!(clean.contains("[REDACTED_API_KEY]"));
        assert!(clean.contains("[REDACTED_SLACK_TOKEN]"));
        assert!(clean.contains("[REDACTED_PHONE]"));

        let noop = PiiSanitizer::with_options(SanitizeOptions {
            redact_secrets: false,
            redact_emails: false,
            redact_phones: false,
        });
        let raw = "alice@example.com +14155552671 sk-proj-abcdefghijklmnop1234";
        let (unchanged, modified) = noop.sanitize_text(raw);
        assert!(!modified);
        assert_eq!(unchanged, raw);

        let (attr_val, attr_mod) = noop.sanitize_attribute("api_key", "supersecretvalue1234");
        assert!(!attr_mod);
        assert_eq!(attr_val, "supersecretvalue1234");
    }
}
