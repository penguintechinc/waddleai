"""Enroll audit rows and the enrollment limit for bad bodies.

A 503 from the flag gate writes no audit row. A bad body from a client without a known token
is a failed claim, so it spends the failure bucket like a bad token. A valid token keeps its
400 with the field name and is never limited.
"""

from services.management.app import audit
from services.management.app.api.v1 import ai_sandbox_agent as agent
from services.management.app.services.rate_limiter import (
    RateLimiterConfig,
    RequestRateLimiter,
    reset_enroll_rate_limiter,
)
from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401
    _AGENT,
    _enroll,
    _flag_on,
    _issue_enrollment_token,
)


def _tight_limiter() -> RequestRateLimiter:
    """Two failures per 60 seconds per client, with the bucket starting full."""
    return RequestRateLimiter(RateLimiterConfig(max_requests=2, window_seconds=60))


def _bad_body() -> dict[str, str]:
    """A dict body whose name is empty, so the field check refuses it."""
    return {"name": "", "platform": "linux", "module_version": "0.1.0"}


async def _enroll_with(client, token: str, body: object):
    """Post an enroll body with the given bearer token."""
    return await client.post(
        f"{_AGENT}/enroll",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
    )


async def test_flag_off_enroll_503_writes_no_audit_row(real_db_client, monkeypatch) -> None:
    """A 503 from the flag gate is not an audited event: nothing was attempted."""
    records: list[audit.AuditRecord] = []
    monkeypatch.setattr(audit, "_write_audit_row", records.append)
    monkeypatch.setattr(agent, "is_feature_enabled", lambda *a, **k: False)
    resp = await _enroll(real_db_client, "not-a-real-token")
    assert resp.status_code == 503
    assert [r for r in records if r.path.endswith("/agent/enroll")] == []


async def test_bad_body_without_a_known_token_spends_the_limit(real_db_client, monkeypatch) -> None:
    """Unknown token plus a bad body is a failed claim: 401, then 429 once the bucket is empty."""
    reset_enroll_rate_limiter(_tight_limiter())
    statuses = [
        (await _enroll_with(real_db_client, "not-a-real-token", _bad_body())).status_code
        for _ in range(3)
    ]
    assert statuses == [401, 401, 429]


async def test_valid_token_with_bad_body_keeps_400_and_is_never_limited(
    real_db_client, rm_headers, team_world
) -> None:
    """The bucket can be empty; a valid token still gets its 400 naming the field, then enrolls."""
    reset_enroll_rate_limiter(_tight_limiter())
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    for _ in range(2):
        assert (await _enroll(real_db_client, "wrong")).status_code == 401
    assert (await _enroll(real_db_client, "wrong")).status_code == 429
    refused = await _enroll_with(real_db_client, token, _bad_body())
    assert refused.status_code == 400
    assert (await refused.get_json())["field"] == "name"
    assert (await _enroll(real_db_client, token)).status_code == 201
