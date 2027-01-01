"""Enrollment tokens and machine credentials for the AI sandbox agent.

An enrollment token is single use and is exchanged once for a machine credential. A credential
is ``wasm_<public_id>.<secret>``: the public id finds the machine, and the secret is checked
against a hash. Only SHA-256 hashes are stored. SHA-256 is enough here because both secrets are
256-bit random values, not passwords, so a slow hash would add cost and no protection.

Nothing in this module logs, and nothing returns a secret except the two ``new_*`` functions,
which are called once, when a token or credential is issued.
"""

import hashlib
import re
import secrets
import uuid

#: Prefix of an enrollment token: ``wase_<secret>``.
ENROLLMENT_TOKEN_PREFIX = "wase_"  # noqa: S105  # nosec B105 - a public prefix, not a secret

#: Prefix of a machine credential: ``wasm_<public_id>.<secret>``.
MACHINE_CREDENTIAL_PREFIX = "wasm_"  # noqa: S105 -- a public prefix, not a secret

_SECRET_BYTES = 32  # token_urlsafe(32) gives 43 URL-safe characters
_SECRET_CHARS = 43
_ENROLLMENT_RE = re.compile(rf"{ENROLLMENT_TOKEN_PREFIX}[A-Za-z0-9_-]{{{_SECRET_CHARS}}}")
_MACHINE_RE = re.compile(
    rf"{MACHINE_CREDENTIAL_PREFIX}"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    rf"\.[A-Za-z0-9_-]{{{_SECRET_CHARS}}}"
)


def _sha256(raw: str) -> str:
    """The lowercase hex SHA-256 of ``raw``, the form stored in the ``*_hash`` columns."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def new_enrollment_token() -> tuple[str, str]:
    """A new single-use enrollment token and its hash.

    The raw token is returned once, to the admin who creates it. Only the hash is stored.
    """
    raw = ENROLLMENT_TOKEN_PREFIX + secrets.token_urlsafe(_SECRET_BYTES)
    return raw, _sha256(raw)


def new_machine_credential(public_id: str) -> tuple[str, str]:
    """A new machine credential for ``public_id`` and its hash.

    Raises ``ValueError`` when ``public_id`` is not a canonical lowercase UUID, so a credential
    can never be issued that ``parse_machine_credential`` would refuse.
    """
    if str(uuid.UUID(public_id)) != public_id:
        raise ValueError("public_id must be a canonical lowercase UUID")
    raw = f"{MACHINE_CREDENTIAL_PREFIX}{public_id}.{secrets.token_urlsafe(_SECRET_BYTES)}"
    return raw, _sha256(raw)


def parse_machine_credential(raw: str) -> tuple[str, str] | None:
    """Split a presented credential into ``(public_id, hash of raw)``.

    Returns None for anything that is not exactly one well-formed machine credential. The
    secret is never returned, so the caller compares hashes, never the raw value.
    """
    if not isinstance(raw, str) or _MACHINE_RE.fullmatch(raw) is None:
        return None
    public_id = raw[len(MACHINE_CREDENTIAL_PREFIX) : len(MACHINE_CREDENTIAL_PREFIX) + 36]
    return public_id, _sha256(raw)


def hash_enrollment_token(raw: str) -> str | None:
    """The stored hash of a presented enrollment token, or None when it is malformed."""
    if not isinstance(raw, str) or _ENROLLMENT_RE.fullmatch(raw) is None:
        return None
    return _sha256(raw)


def new_public_id() -> str:
    """A fresh machine public id: a canonical lowercase UUID v4."""
    return str(uuid.uuid4())
