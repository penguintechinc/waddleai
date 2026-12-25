"""Machine responses carry UTC instants that end in Z, so the module reads them unambiguously.

The stored times are naive UTC. Each response time must parse with a zero offset, and the
string itself must end in Z.
"""

from datetime import UTC, datetime

from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401
    _enroll,
    _flag_on,
    _issue_enrollment_token,
    _rotate,
)


def _assert_utc_z(value: str) -> None:
    """The value ends in Z and is an instant at UTC, not a naive local-looking string."""
    assert value.endswith("Z"), value
    parsed = datetime.fromisoformat(value)
    assert parsed.utcoffset() == UTC.utcoffset(None), value


async def test_enroll_expires_at_is_utc_z(real_db_client, rm_headers) -> None:
    """The credential expiry returned at enrollment ends in Z."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    resp = await _enroll(real_db_client, token)
    assert resp.status_code == 201
    data = (await resp.get_json())["data"]
    _assert_utc_z(data["expires_at"])
    _assert_utc_z((await resp.get_json())["meta"]["timestamp"])


async def test_rotate_expires_at_and_activate_by_are_utc_z(real_db_client, rm_headers) -> None:
    """A rotation returns both deadlines as UTC instants ending in Z."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    enrolled = await _enroll(real_db_client, token)
    credential = (await enrolled.get_json())["data"]["credential"]
    resp = await _rotate(real_db_client, credential)
    assert resp.status_code == 200
    data = (await resp.get_json())["data"]
    _assert_utc_z(data["expires_at"])
    _assert_utc_z(data["activate_by"])
