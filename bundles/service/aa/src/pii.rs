//! Defense-in-depth PII and secret redaction for all `aa:*` service outputs.
//! Every exported tool declares `returns_pii: false` per Foundation D41/D46;
//! this module scrubs common PII/secret patterns before persistence or output.

/// Sanitizes free-form text by redacting email addresses, bearer/API tokens,
/// SSN-like patterns, and phone numbers so outputs never leak raw PII.
pub fn sanitize_text(input: &str) -> String {
    let mut tokens_out = Vec::new();
    for part in input.split_inclusive(char::is_whitespace) {
        let trimmed = part.trim_end();
        let trailing = &part[trimmed.len()..];
        let scrubbed = scrub_token(trimmed);
        tokens_out.push(scrubbed);
        tokens_out.push(trailing.to_string());
    }
    tokens_out.concat()
}

fn scrub_token(token: &str) -> String {
    let stripped = token.trim_matches(|c: char| {
        matches!(
            c,
            ',' | '.' | ';' | ':' | '(' | ')' | '"' | '\'' | '<' | '>'
        )
    });
    if looks_like_email(stripped) {
        return replace_inner(token, stripped, "[REDACTED_EMAIL]");
    }
    if looks_like_secret(stripped) {
        return replace_inner(token, stripped, "[REDACTED_SECRET]");
    }
    if looks_like_ssn(stripped) {
        return replace_inner(token, stripped, "[REDACTED_SSN]");
    }
    if looks_like_phone(stripped) {
        return replace_inner(token, stripped, "[REDACTED_PHONE]");
    }
    token.to_string()
}

fn replace_inner(full: &str, inner: &str, replacement: &str) -> String {
    if inner.is_empty() {
        return full.to_string();
    }
    full.replacen(inner, replacement, 1)
}

fn looks_like_email(s: &str) -> bool {
    let Some((local, domain)) = s.split_once('@') else {
        return false;
    };
    !local.is_empty()
        && !domain.is_empty()
        && !domain.contains('@')
        && domain.contains('.')
        && !domain.starts_with('.')
        && !domain.ends_with('.')
}

fn looks_like_secret(s: &str) -> bool {
    let lower = s.to_ascii_lowercase();
    let known_prefix = lower.starts_with("sk-")
        || lower.starts_with("ghp_")
        || lower.starts_with("gho_")
        || lower.starts_with("xoxb-")
        || lower.starts_with("xoxp-")
        || lower.starts_with("akia")
        || lower.starts_with("eyjhbg"); // base64 JWT header `{"alg`
    known_prefix && s.len() >= 16
}

fn looks_like_ssn(s: &str) -> bool {
    let bytes = s.as_bytes();
    bytes.len() == 11
        && bytes[3] == b'-'
        && bytes[6] == b'-'
        && bytes[0..3].iter().all(u8::is_ascii_digit)
        && bytes[4..6].iter().all(u8::is_ascii_digit)
        && bytes[7..11].iter().all(u8::is_ascii_digit)
}

fn looks_like_phone(s: &str) -> bool {
    let digits: usize = s.bytes().filter(u8::is_ascii_digit).count();
    let has_separator = s.contains('-') || s.contains('(') || s.starts_with('+');
    let allowed_chars = s
        .bytes()
        .all(|b| b.is_ascii_digit() || matches!(b, b'+' | b'-' | b'(' | b')'));
    allowed_chars && has_separator && (10..=15).contains(&digits)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scrubs_email_secret_ssn_and_phone() {
        let raw = "Contact alice@example.com or +1-555-867-5309 with token sk-1234567890abcdef and ssn 123-45-6789.";
        let clean = sanitize_text(raw);
        assert!(!clean.contains("alice@example.com"));
        assert!(!clean.contains("sk-1234567890abcdef"));
        assert!(!clean.contains("123-45-6789"));
        assert!(!clean.contains("555-867-5309"));
        assert!(clean.contains("[REDACTED_EMAIL]"));
        assert!(clean.contains("[REDACTED_SECRET]"));
        assert!(clean.contains("[REDACTED_SSN]"));
        assert!(clean.contains("[REDACTED_PHONE]"));
    }

    #[test]
    fn preserves_uuids_and_code_identifiers() {
        let raw =
            "Task 550e8400-e29b-41d4-a716-446655440000 updated in crates/aa_service/src/lib.rs";
        assert_eq!(sanitize_text(raw), raw);
    }
}
