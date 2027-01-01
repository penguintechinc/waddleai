"""Enrollment failure limit: bad tokens are slowed to 429; a valid token is never limited.

The limiter is installed with a tiny bucket so the test does not need many requests. Each test
resets it afterwards through the real-database fixture.
"""

from services.management.app import audit
from services.management.app.services.rate_limiter import (
    RateLimiterConfig,
    RequestRateLimiter,
    reset_enroll_rate_limiter,
)
from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401
    _enroll,
    _flag_on,
    _issue_enrollment_token,
)


def _tight_limiter() -> RequestRateLimiter:
    """Two failures per 60 seconds per client, with the bucket starting full."""
    return RequestRateLimiter(RateLimiterConfig(max_requests=2, window_seconds=60))


async def test_repeated_bad_tokens_get_429_with_retry_after(real_db_client, monkeypatch) -> None:
    """Failures spend the bucket; the call past its limit is 429 and says when to retry."""
    reset_enroll_rate_limiter(_tight_limiter())
    assert (await _enroll(real_db_client, "not-a-real-token")).status_code == 401
    assert (await _enroll(real_db_client, "not-a-real-token")).status_code == 401
    limited = await _enroll(real_db_client, "not-a-real-token")
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1
    assert (await limited.get_json()) == {"error": "Too many failed enrollment attempts"}


async def test_valid_token_is_never_limited(real_db_client, rm_headers, team_world) -> None:
    """A valid token enrolls even after the failure bucket is empty."""
    reset_enroll_rate_limiter(_tight_limiter())
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    for _ in range(2):
        assert (await _enroll(real_db_client, "wrong")).status_code == 401
    assert (await _enroll(real_db_client, "wrong")).status_code == 429
    assert (await _enroll(real_db_client, token)).status_code == 201


async def test_rate_limited_refusal_is_not_audited(real_db_client, monkeypatch) -> None:
    """A 429 writes no audit row; the 401s before it are audited without an organisation."""
    records: list[audit.AuditRecord] = []
    monkeypatch.setattr(audit, "_write_audit_row", records.append)
    reset_enroll_rate_limiter(_tight_limiter())
    for _ in range(3):
        await _enroll(real_db_client, "wrong")
    statuses = [r.status_code for r in records if r.path.endswith("/agent/enroll")]
    assert statuses == [401, 401]
    assert all(r.organization_id is None for r in records)


def test_enroll_limiter_reads_its_own_environment(monkeypatch) -> None:
    """The enrollment limit has its own variables and is not tied to the auth limiter."""
    monkeypatch.setenv("AI_SANDBOX_ENROLL_RATE_LIMIT_MAX_REQUESTS", "4")
    monkeypatch.setenv("AI_SANDBOX_ENROLL_RATE_LIMIT_WINDOW_SECONDS", "30")
    monkeypatch.setenv("AUTH_RATE_LIMIT_MAX_REQUESTS", "99")
    config = RateLimiterConfig.from_env("AI_SANDBOX_ENROLL_RATE_LIMIT")
    assert (config.max_requests, config.window_seconds, config.enabled) == (4, 30, True)


def test_enroll_limiter_can_be_disabled_and_falls_back_on_nonsense(monkeypatch) -> None:
    """A disabled flag switches the limit off; a non-numeric value falls back to the default."""
    monkeypatch.setenv("AI_SANDBOX_ENROLL_RATE_LIMIT_ENABLED", "off")
    monkeypatch.setenv("AI_SANDBOX_ENROLL_RATE_LIMIT_MAX_REQUESTS", "lots")
    config = RateLimiterConfig.from_env("AI_SANDBOX_ENROLL_RATE_LIMIT")
    assert config.enabled is False
    assert config.max_requests == 10
