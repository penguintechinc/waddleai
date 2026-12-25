"""Enroll audit rows and the enrollment limit for bad bodies.

A 503 from the flag gate writes no audit row. A bad body from a client without a known token
is a failed claim, so it spends the failure bucket like a bad token. A valid token keeps its
400 with the field name and is never limited.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import update

from services.management.app import audit
from services.management.app.api.v1 import ai_sandbox_agent as agent
from services.management.app.api.v1._ai_sandbox_common import model_table
from services.management.app.models_ai_sandbox import AISandboxEnrollmentToken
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


def _oversized_body() -> dict[str, str]:
    """A dict body larger than the 2 MiB application limit, with a valid shape otherwise."""
    return {"name": "x" * (2 * 1024 * 1024 + 16), "platform": "linux", "module_version": "0.1.0"}


async def test_junk_token_with_oversized_body_is_limited_not_413(real_db_client) -> None:
    """An unknown token never reads the body: an oversized one is a failed claim (401, then 429)."""
    reset_enroll_rate_limiter(_tight_limiter())
    statuses = [
        (await _enroll_with(real_db_client, "not-a-real-token", _oversized_body())).status_code
        for _ in range(3)
    ]
    assert statuses == [401, 401, 429]


async def test_no_token_with_oversized_body_is_limited_not_413(real_db_client) -> None:
    """A request with no bearer token and an oversized body spends the same failure bucket."""
    reset_enroll_rate_limiter(_tight_limiter())
    statuses = [
        (await real_db_client.post(f"{_AGENT}/enroll", json=_oversized_body())).status_code
        for _ in range(3)
    ]
    assert statuses == [401, 401, 429]


def _set_token_state(team_world, token: str, state: str) -> None:
    """Put a stored enrollment token into a used, expired or revoked state, in the database."""
    now = datetime.utcnow()
    values = {
        "used": {"used_at": now},
        "expired": {"expires_at": now - timedelta(hours=1)},
        "revoked": {"revoked_at": now},
    }[state]
    tokens = model_table(AISandboxEnrollmentToken)
    with team_world.db.engine.begin() as conn:
        conn.execute(
            update(tokens)
            .where(tokens.c.token_hash == agent.hash_enrollment_token(token))
            .values(**values)
        )


@pytest.mark.parametrize("state", ["used", "expired", "revoked"])
async def test_unusable_token_with_bad_body_is_limited(
    real_db_client, rm_headers, team_world, state
) -> None:
    """A token that cannot be claimed is a failed claim even with a bad body: 401, then 429."""
    reset_enroll_rate_limiter(_tight_limiter())
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _set_token_state(team_world, token, state)
    statuses = [
        (await _enroll_with(real_db_client, token, _bad_body())).status_code for _ in range(3)
    ]
    assert statuses == [401, 401, 429]


@pytest.mark.parametrize("state", ["used", "expired", "revoked"])
async def test_unusable_token_with_oversized_body_is_limited(
    real_db_client, rm_headers, team_world, state
) -> None:
    """A token that cannot be claimed never gets its body read: 401, then 429, not 413."""
    reset_enroll_rate_limiter(_tight_limiter())
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _set_token_state(team_world, token, state)
    statuses = [
        (await _enroll_with(real_db_client, token, _oversized_body())).status_code for _ in range(3)
    ]
    assert statuses == [401, 401, 429]
