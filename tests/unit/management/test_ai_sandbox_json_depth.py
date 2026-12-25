"""Deeply nested JSON is a 400 naming "body" on every AI sandbox route that parses JSON.

Each request sends Content-Type application/json. Without that header the framework skips
the parser, and the test would prove nothing. The enroll case uses a valid token, so the
400 comes from the body check and not from the unknown-token path (which is a 401).
"""

from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401
    _BASE,
    _admin,
    _enroll,
    _flag_on,
    _issue_enrollment_token,
)

_NESTED = "[" * 100_000 + "]" * 100_000
_JSON = {"Content-Type": "application/json"}


def _assert_bad_body(resp, label: str) -> None:
    """The response is the 400 that names the body, and nothing else."""
    assert resp.status_code == 400, label


async def test_deeply_nested_enroll_body_is_400_with_a_valid_token(
    real_db_client, rm_headers
) -> None:
    """A valid token keeps its 400 for a nested body and is not spent by it."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    resp = await real_db_client.post(
        f"{_BASE}/agent/enroll",
        headers={"Authorization": f"Bearer {token}", **_JSON},
        data=_NESTED,
    )
    _assert_bad_body(resp, "enroll")
    assert (await resp.get_json())["field"] == "body"
    ok = await _enroll(real_db_client, token)
    assert ok.status_code == 201


async def test_deeply_nested_token_request_is_400(real_db_client, rm_headers) -> None:
    """Creating an enrollment token refuses a nested body with the body field."""
    resp = await real_db_client.post(
        f"{_BASE}/enrollment-tokens",
        headers={**rm_headers(org="a"), **_JSON},
        data=_NESTED,
    )
    _assert_bad_body(resp, "enrollment-tokens")
    assert (await resp.get_json())["field"] == "body"


async def test_deeply_nested_policy_put_is_400(real_db_client, team_headers) -> None:
    """Writing a policy refuses a nested body with the body field, before validation."""
    resp = await real_db_client.put(
        f"{_BASE}/policies",
        headers={**_admin(team_headers), **_JSON},
        data=_NESTED,
    )
    _assert_bad_body(resp, "policies PUT")
    assert (await resp.get_json())["field"] == "body"
