"""Enrollment token and machine credential formats, hashes and parsing."""

import hashlib
import re
import uuid

import pytest

from shared.ai_sandbox.credentials import (
    new_enrollment_token,
    new_machine_credential,
    parse_machine_credential,
)

_HEX64 = re.compile(r"[0-9a-f]{64}")


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def test_enrollment_token_format_and_hash() -> None:
    """A token is ``wase_`` plus 256 random bits; the hash is its SHA-256 hex digest."""
    raw, digest = new_enrollment_token()
    assert raw.startswith("wase_")
    assert len(raw) == len("wase_") + 43  # token_urlsafe(32) is 43 characters
    assert _HEX64.fullmatch(digest)
    assert digest == _sha(raw)


def test_enrollment_tokens_are_unique() -> None:
    """Two calls never return the same secret."""
    seen = {new_enrollment_token()[0] for _ in range(50)}
    assert len(seen) == 50


def test_machine_credential_format_and_hash() -> None:
    """A credential is ``wasm_<public_id>.<secret>``; the hash covers the whole string."""
    public_id = str(uuid.uuid4())
    raw, digest = new_machine_credential(public_id)
    assert raw.startswith(f"wasm_{public_id}.")
    assert _HEX64.fullmatch(digest)
    assert digest == _sha(raw)


def test_machine_credential_parses_to_public_id_and_hash() -> None:
    """Parsing returns the public id and the hash of the raw credential, never the secret."""
    public_id = str(uuid.uuid4())
    raw, digest = new_machine_credential(public_id)
    assert parse_machine_credential(raw) == (public_id, digest)


def test_machine_credential_rejects_bad_public_id() -> None:
    """A public id that is not a canonical UUID cannot be issued."""
    with pytest.raises(ValueError):
        new_machine_credential("not-a-uuid")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        " ",
        "wasm_",
        "wase_" + "a" * 43,  # an enrollment token is not a machine credential
        "wasm_notauuid." + "a" * 43,
        f"wasm_{uuid.uuid4()}.",
        f"wasm_{uuid.uuid4()}.short",
        f"wasm_{uuid.uuid4()}.{'a' * 43}.extra",
        f"wasm_{str(uuid.uuid4()).upper()}.{'a' * 43}",
        f"Bearer wasm_{uuid.uuid4()}.{'a' * 43}",
        f" wasm_{uuid.uuid4()}.{'a' * 43}",
        f"wasm_{uuid.uuid4()}.{'a' * 42}!",
        "eyJhbGciOiJIUzI1NiJ9.e30.c2ln",  # a JWT
    ],
)
def test_parse_rejects_malformed_credentials(raw: str) -> None:
    """Anything that is not exactly one machine credential parses to None."""
    assert parse_machine_credential(raw) is None
