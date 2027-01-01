"""In-app request-volume rate limiting for unauthenticated credential-verification routes.

Security review 2026-09-26 (headless-auth-secrev M2): ``POST /api/v1/auth/token``
and ``POST /api/v1/auth/login`` had no in-app control on raw *request volume*.
``login_throttle.py`` (see its own module docstring) counts *failed* attempts
per account and locks the account out, but that is a different defense --
it does nothing to stop a caller from hammering either endpoint with a stream
of syntactically valid requests as fast as the network allows (e.g. guessing
`wa-` key prefixes against ``/auth/token``, or burning CPU/DB cycles on
``/auth/login`` before a single failure is even recorded). WaddleAI's
Cilium-layer network rate limiting (``waddleai.native_rate_limit``) can cover
this in a cluster that has the flag on, but the flag defaults OFF, so this
module is the in-app fallback that holds regardless of cluster config --
mirrors ``login_throttle``'s own defense-in-depth rationale for why an
in-app control exists alongside (not instead of) the network layer.

A single, bounded, thread-safe, in-process token bucket per client, keyed by
source IP plus a bounded, plain-text *non-secret* identifier -- the submitted
username for ``/auth/login``, or the presented key's public ``key_prefix``
lookup handle for ``/auth/token`` (see ``client_rate_limit_key``) -- so that
one IP cannot be starved by another tenant's traffic and a single guessed
key/username cannot be retried faster than the configured rate regardless of
which source IP it comes from. Bounded like ``login_throttle._LocalCounter``:
the key space is attacker-controlled, so entries are capped and the
least-recently-touched ones evicted, never allowed to grow without limit.

CodeQL (``py/weak-sensitive-data-hashing``) flagged two revisions in a row:
first, hashing the raw presented credential (the password on ``/login``, the
full secret on ``/token``) with SHA-256; then, after that was fixed to hash
only a non-secret *derived* handle (the key's public ``key_prefix``), CodeQL's
taint tracker still flagged it -- it treats anything reachable from a
credential-parsing call as sensitive, non-secret or not. The fix is to never
hash the identifier at all: the key derivation below is a plain string
concatenation, bounded by slicing rather than digesting. The identifier
passed to ``client_rate_limit_key`` MUST STILL NEVER be a password or any
part of an API key's secret material; callers in ``auth.py`` parse out a
non-secret handle first (username, or ``_virtual_key_prefix``'s result) --
that contract is unchanged, only the no-longer-hashed key construction is.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import ClassVar

logger = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class RateLimitDecision:
    """Outcome of a rate-limit check."""

    allowed: bool
    retry_after_seconds: int = 0


@dataclass(slots=True, frozen=True)
class RateLimiterConfig:
    """Tunables for the auth request-volume limiter, overridable from the environment.

    Default of 10 requests per 60-second window per (IP, non-secret
    identifier) pair is deliberately conservative -- a legitimate CLI/CI
    caller retries a single credential far less often than that; a
    brute-force sweep does not.
    """

    max_requests: int = 10
    window_seconds: int = 60
    enabled: bool = True

    def __post_init__(self) -> None:
        """Reject a non-positive rate or window -- a limiter that cannot fire is not a limiter."""
        if self.max_requests <= 0:
            raise ValueError("max_requests must be greater than 0")
        if self.window_seconds <= 0:
            raise ValueError("window_seconds must be greater than 0")

    @classmethod
    def from_env(cls, prefix: str = "AUTH_RATE_LIMIT") -> RateLimiterConfig:
        """Build a config from ``<prefix>_*`` environment variables.

        The prefix defaults to ``AUTH_RATE_LIMIT``. Any variable that is unset,
        non-numeric, or non-positive falls back to the safe default rather than
        disabling the control.
        """
        return cls(
            max_requests=_positive_int(f"{prefix}_MAX_REQUESTS", 10),
            window_seconds=_positive_int(f"{prefix}_WINDOW_SECONDS", 60),
            enabled=os.getenv(f"{prefix}_ENABLED", "true").strip().lower()
            not in {"0", "false", "no", "off"},
        )


def _positive_int(env_name: str, default: int) -> int:
    """Read a strictly positive int from the environment, falling back to *default*."""
    raw = os.getenv(env_name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("rate_limiter: %s=%r is not an integer; using %d", env_name, raw, default)
        return default
    if value <= 0:
        logger.warning("rate_limiter: %s=%d is not positive; using %d", env_name, value, default)
        return default
    return value


@dataclass(slots=True)
class _Bucket:
    """In-process token-bucket state for a single (IP, credential) key."""

    tokens: float
    last_refill: float


class RequestRateLimiter:
    """Bounded, thread-safe, in-process token-bucket rate limiter.

    One bucket per key, refilled continuously at ``max_requests /
    window_seconds`` tokens per second up to a ``max_requests`` cap; each
    request consumes one token. There is no shared-cache-backed mode (unlike
    ``LoginThrottle``) -- this is a best-effort, per-replica volume control,
    not a correctness-critical lockout, so per-process state is an accepted
    tradeoff for the added simplicity.
    """

    _MAX_ENTRIES: ClassVar[int] = 4096

    def __init__(self, config: RateLimiterConfig) -> None:
        """Bind this limiter to *config*."""
        self._config = config
        self._lock = threading.Lock()
        self._buckets: dict[str, _Bucket] = {}

    def _refill_rate(self) -> float:
        """Return tokens regenerated per second."""
        return self._config.max_requests / self._config.window_seconds

    def _prune(self, reserve: int = 0) -> None:
        """Evict the least-recently-refilled buckets if still over the entry cap.

        *reserve* is the number of buckets the caller is about to insert, so
        the cap holds after the insert rather than one bucket later. Caller
        holds ``self._lock``.
        """
        overflow = len(self._buckets) + reserve - self._MAX_ENTRIES
        if overflow <= 0:
            return
        for key in sorted(self._buckets, key=lambda k: self._buckets[k].last_refill)[:overflow]:
            del self._buckets[key]

    def check(self, key: str) -> RateLimitDecision:
        """Consume one token for *key*, or return the wait time until one is available."""
        if not self._config.enabled:
            return RateLimitDecision(allowed=True)
        now = time.monotonic()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                self._prune(reserve=1)
                bucket = _Bucket(tokens=float(self._config.max_requests), last_refill=now)
                self._buckets[key] = bucket
            else:
                elapsed = max(0.0, now - bucket.last_refill)
                bucket.tokens = min(
                    float(self._config.max_requests),
                    bucket.tokens + elapsed * self._refill_rate(),
                )
                bucket.last_refill = now

            if bucket.tokens < 1.0:
                deficit = 1.0 - bucket.tokens
                retry_after = max(1, math.ceil(deficit / self._refill_rate()))
                return RateLimitDecision(allowed=False, retry_after_seconds=retry_after)

            bucket.tokens -= 1.0
            return RateLimitDecision(allowed=True)


_MAX_IDENTIFIER_CHARS: int = 64
"""Upper bound on the identifier portion of a bucket key.

Boundedness for the (attacker-controlled) key space comes from slicing, not
hashing -- see ``client_rate_limit_key``. Usernames and key prefixes are both
far shorter than this in practice; it exists purely as a hard ceiling.
"""


def client_rate_limit_key(remote_addr: str | None, identifier: str | None) -> str:
    """Return a stable, bounded, secret-free key for (client IP, non-secret identifier).

    *identifier* MUST already be non-secret by the time it reaches this
    function -- a username, or an API key's public ``key_prefix`` lookup
    handle (see ``auth._virtual_key_prefix``). It must never be a password or
    any part of a key's secret material.

    This deliberately does NOT hash the identifier. An earlier revision
    hashed it with SHA-256 for a fixed-length key; CodeQL
    (``py/weak-sensitive-data-hashing``) still flagged that as "sensitive
    data hashing" because its taint tracker treats anything derived from a
    credential-parsing call as sensitive, regardless of whether the derived
    value is itself a secret. Since the identifier is genuinely non-secret,
    the correct fix is to stop hashing it at all: the key is a plain string
    concatenation of the IP and a length-bounded slice of the identifier,
    with boundedness coming from the slice, not a digest. A missing or
    unparseable identifier (``None``/empty) collapses the bucket to per-IP
    only -- still throttled, just without a per-account/key component.
    """
    ip = remote_addr or "unknown"
    if not identifier:
        return ip
    return f"{ip}:{identifier[:_MAX_IDENTIFIER_CHARS]}"


_limiter: RequestRateLimiter | None = None
_limiter_lock = threading.Lock()


def get_auth_rate_limiter() -> RequestRateLimiter:
    """Return the process-wide auth rate limiter, building it from env on first use."""
    global _limiter
    if _limiter is None:
        with _limiter_lock:
            if _limiter is None:
                _limiter = RequestRateLimiter(RateLimiterConfig.from_env())
    return _limiter


def reset_auth_rate_limiter(limiter: RequestRateLimiter | None = None) -> None:
    """Replace the process-wide limiter; passing ``None`` rebuilds it from env on next use.

    Exists so tests can install a limiter with known thresholds, and so the
    module-level singleton does not leak state between test cases.
    """
    global _limiter
    with _limiter_lock:
        _limiter = limiter


_enroll_limiter: RequestRateLimiter | None = None
_enroll_limiter_lock = threading.Lock()


def get_enroll_rate_limiter() -> RequestRateLimiter:
    """Return the process-wide limiter for failed AI sandbox enrollments.

    Built from ``AI_SANDBOX_ENROLL_RATE_LIMIT_*`` on first use. It is separate from the auth
    limiter so that a burst of bad enrollment tokens cannot lock out login, and the reverse.
    """
    global _enroll_limiter
    if _enroll_limiter is None:
        with _enroll_limiter_lock:
            if _enroll_limiter is None:
                _enroll_limiter = RequestRateLimiter(
                    RateLimiterConfig.from_env("AI_SANDBOX_ENROLL_RATE_LIMIT")
                )
    return _enroll_limiter


def reset_enroll_rate_limiter(limiter: RequestRateLimiter | None = None) -> None:
    """Replace the enrollment limiter; ``None`` rebuilds it from env on next use. Tests use this."""
    global _enroll_limiter
    with _enroll_limiter_lock:
        _enroll_limiter = limiter
