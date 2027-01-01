"""AI sandbox machine administration: enrollment tokens, machine listing and revocation.

Runs the HTTP routes against the ``team_world`` database. Tokens and credentials are checked
for absence from every list, error body and stored plaintext column.
"""

import hashlib
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text

from tests.unit.management.ai_sandbox_fixtures import (
    _BASE,
    _enroll,
    _flag_on,  # noqa: F401
    _issue_enrollment_token,
    _rows,
)

_TOKENS = f"{_BASE}/enrollment-tokens"
_MACHINES = f"{_BASE}/machines"
_UNKNOWN_UUID = "00000000-0000-4000-8000-000000000000"


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _set(w: Any, sql: str, **params: Any) -> None:
    """Run one raw UPDATE on the test database, bypassing the API."""
    with w.db.engine.begin() as conn:
        conn.execute(text(sql), params)


async def _create_token(client, headers, body: dict[str, Any]) -> Any:
    return await client.post(_TOKENS, headers=headers, json=body)


async def test_create_token_shows_secret_once_and_stores_only_hash(
    real_db_client, rm_headers, team_world
) -> None:
    """The token is returned once; the table holds its SHA-256 and not the token."""
    w = team_world
    resp = await _create_token(
        real_db_client,
        rm_headers(org="a"),
        {"label": "laptop", "team_id": w.t["a1"], "expires_in_hours": 2},
    )
    assert resp.status_code == 201
    data = (await resp.get_json())["data"]
    token = data["token"]
    assert token.startswith("wase_")
    assert data["organization_id"] == w.org["a"]
    assert data["team_id"] == w.t["a1"]
    row = _rows(w, "ai_sandbox_enrollment_tokens")[0]
    assert row["token_hash"] == _sha(token)
    assert token not in repr(row)
    lifetime = row["expires_at"] - row["created_at"]
    assert timedelta(hours=1, minutes=59) < lifetime <= timedelta(hours=2)


async def test_token_defaults_to_24_hours(real_db_client, team_headers, team_world) -> None:
    """Without expires_in_hours the token lasts 24 hours."""
    w = team_world
    resp = await _create_token(
        real_db_client, team_headers("boss"), {"label": "x", "organization_id": w.org["a"]}
    )
    assert resp.status_code == 201
    row = _rows(w, "ai_sandbox_enrollment_tokens")[0]
    lifetime = row["expires_at"] - row["created_at"]
    assert timedelta(hours=23, minutes=59) < lifetime <= timedelta(hours=24)


async def test_lists_never_contain_secrets(real_db_client, rm_headers, team_world) -> None:
    """Token and machine lists carry no token, credential or hash."""
    headers = rm_headers(org="a")
    token = await _issue_enrollment_token(real_db_client, headers, label="laptop")
    enrolled = await _enroll(real_db_client, token, name="box")
    credential = (await enrolled.get_json())["data"]["credential"]
    tokens = await real_db_client.get(_TOKENS, headers=headers)
    machines = await real_db_client.get(_MACHINES, headers=headers)
    assert tokens.status_code == machines.status_code == 200
    for body in (await tokens.get_data(), await machines.get_data()):
        rendered = body.decode()
        for secret in (token, credential, _sha(token), _sha(credential)):
            assert secret not in rendered
        assert "token_hash" not in rendered
        assert "credential_hash" not in rendered


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({}, "label"),
        ({"label": "   "}, "label"),
        ({"label": "x" * 256}, "label"),
        ({"label": "bad\x07bell"}, "label"),
        ({"label": 7}, "label"),
        ({"label": "ok", "expires_in_hours": 0}, "expires_in_hours"),
        ({"label": "ok", "expires_in_hours": 169}, "expires_in_hours"),
        ({"label": "ok", "expires_in_hours": True}, "expires_in_hours"),
        ({"label": "ok", "expires_in_hours": "2"}, "expires_in_hours"),
        ({"label": "ok", "team_id": True}, "team_id"),
        ({"label": "ok", "team_id": 0}, "team_id"),
        ({"label": "ok", "organization_id": 1.5}, "organization_id"),
    ],
)
async def test_token_body_validation_names_the_field(
    real_db_client, rm_headers, team_world, body, field
) -> None:
    """A refused body answers 400 naming the field, and never echoes the submitted value."""
    resp = await _create_token(real_db_client, rm_headers(org="a"), body)
    assert resp.status_code == 400
    payload = await resp.get_json()
    assert payload["field"] == field
    assert "bad\x07bell" not in str(payload)
    assert _rows(team_world, "ai_sandbox_enrollment_tokens") == []


async def test_token_team_must_belong_to_token_org(real_db_client, rm_headers, team_world) -> None:
    """A team from another organisation is 404, the same as an unknown team."""
    w = team_world
    foreign = await _create_token(
        real_db_client, rm_headers(org="a"), {"label": "x", "team_id": w.t["b1"]}
    )
    unknown = await _create_token(
        real_db_client, rm_headers(org="a"), {"label": "x", "team_id": 999999}
    )
    assert foreign.status_code == unknown.status_code == 404
    assert await foreign.get_data() == await unknown.get_data()


async def test_admin_names_the_organisation(real_db_client, team_headers, team_world) -> None:
    """A platform admin must name the organisation, and the token then belongs to it."""
    w = team_world
    admin = team_headers("boss")
    missing = await _create_token(real_db_client, admin, {"label": "x"})
    assert missing.status_code == 400
    assert await missing.get_json() == {"error": "organization_id is required"}
    ok = await _create_token(real_db_client, admin, {"label": "x", "organization_id": w.org["b"]})
    assert ok.status_code == 201
    assert (await ok.get_json())["data"]["organization_id"] == w.org["b"]


async def test_non_admin_body_organisation_is_ignored(
    real_db_client, rm_headers, team_world
) -> None:
    """A non-admin's body organisation is ignored: the token takes the caller's own org."""
    w = team_world
    resp = await _create_token(
        real_db_client, rm_headers(org="a"), {"label": "x", "organization_id": w.org["b"]}
    )
    assert resp.status_code == 201
    assert (await resp.get_json())["data"]["organization_id"] == w.org["a"]
    rows = _rows(w, "ai_sandbox_enrollment_tokens")
    assert [r["organization_id"] for r in rows] == [w.org["a"]]


async def test_token_response_is_not_cached(real_db_client, rm_headers, team_world) -> None:
    """The response that carries an enrollment token is marked no-store."""
    resp = await _create_token(real_db_client, rm_headers(org="a"), {"label": "x"})
    assert resp.status_code == 201
    assert resp.headers["Cache-Control"] == "no-store"


async def test_machine_list_foreign_or_unknown_team_is_404(
    real_db_client, rm_headers, team_world
) -> None:
    """A team filter naming a foreign or unknown team is 404, the same body for both."""
    w = team_world
    foreign = await real_db_client.get(
        f"{_MACHINES}?team_id={w.t['b1']}", headers=rm_headers(org="a")
    )
    unknown = await real_db_client.get(f"{_MACHINES}?team_id=99999", headers=rm_headers(org="a"))
    admin_unknown = await real_db_client.get(f"{_MACHINES}?team_id=99999", headers=rm_headers())
    assert foreign.status_code == unknown.status_code == admin_unknown.status_code == 404
    assert await foreign.get_data() == await unknown.get_data() == await admin_unknown.get_data()
    own = await real_db_client.get(f"{_MACHINES}?team_id={w.t['a1']}", headers=rm_headers(org="a"))
    assert own.status_code == 200


async def test_database_errors_on_machine_routes_map_to_the_envelope(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A driver failure on a machine route answers the fixed 503 body, with no driver text."""
    from sqlalchemy.exc import OperationalError

    from services.management.app.api.v1 import ai_sandbox_machines as machines

    def _boom(*_args, **_kwargs):
        raise OperationalError("SELECT secret_sql", {}, Exception("driver says secret"))

    monkeypatch.setattr(machines, "_revoke_machine", _boom)
    monkeypatch.setattr(machines, "_revoke_token", _boom)
    monkeypatch.setattr(machines, "team_in_org", _boom)
    headers = rm_headers(org="a")
    revoke_machine = await real_db_client.post(
        f"{_MACHINES}/{_UNKNOWN_UUID}/revoke", headers=headers
    )
    revoke_token = await real_db_client.delete(f"{_TOKENS}/1", headers=headers)
    create = await _create_token(real_db_client, headers, {"label": "x", "team_id": 1})
    for resp in (revoke_machine, revoke_token, create):
        assert resp.status_code == 503
        body = await resp.get_data()
        assert b"secret" not in body


async def test_token_list_is_tenant_scoped(real_db_client, rm_headers, team_headers) -> None:
    """Each organisation lists only its own tokens; the platform admin lists all of them."""
    await _issue_enrollment_token(real_db_client, rm_headers(org="a"), label="a-token")
    await _issue_enrollment_token(real_db_client, rm_headers(org="b"), label="b-token")

    async def _labels(headers) -> set[str]:
        resp = await real_db_client.get(_TOKENS, headers=headers)
        assert resp.status_code == 200
        return {t["label"] for t in (await resp.get_json())["data"]}

    assert await _labels(rm_headers(org="a")) == {"a-token"}
    assert await _labels(rm_headers(org="b")) == {"b-token"}
    assert await _labels(team_headers("boss")) == {"a-token", "b-token"}


async def test_token_status_reflects_state(real_db_client, rm_headers, team_world) -> None:
    """A token reads as active, used, revoked or expired in the list."""
    w = team_world
    headers = rm_headers(org="a")
    used = await _issue_enrollment_token(real_db_client, headers, label="used")
    await _enroll(real_db_client, used)
    await _issue_enrollment_token(real_db_client, headers, label="active")
    await _issue_enrollment_token(real_db_client, headers, label="revoked")
    await _issue_enrollment_token(real_db_client, headers, label="expired")
    revoked_id = _rows(w, "ai_sandbox_enrollment_tokens")[2]["id"]
    await real_db_client.delete(f"{_TOKENS}/{revoked_id}", headers=headers)
    _set(
        w,
        "UPDATE ai_sandbox_enrollment_tokens SET expires_at = :t WHERE label = 'expired'",
        t=datetime.utcnow() - timedelta(hours=1),
    )
    listing = (await (await real_db_client.get(_TOKENS, headers=headers)).get_json())["data"]
    assert {t["label"]: t["status"] for t in listing} == {
        "used": "used",
        "active": "active",
        "revoked": "revoked",
        "expired": "expired",
    }


async def test_delete_token_revokes_and_is_idempotent(
    real_db_client, rm_headers, team_world
) -> None:
    """DELETE revokes the token. Repeating it is harmless; a foreign id is 404."""
    w = team_world
    headers = rm_headers(org="a")
    token = await _issue_enrollment_token(real_db_client, headers, label="x")
    token_id = _rows(w, "ai_sandbox_enrollment_tokens")[0]["id"]
    first = await real_db_client.delete(f"{_TOKENS}/{token_id}", headers=headers)
    again = await real_db_client.delete(f"{_TOKENS}/{token_id}", headers=headers)
    assert first.status_code == again.status_code == 200
    assert _rows(w, "ai_sandbox_enrollment_tokens")[0]["revoked_at"] is not None
    assert (await _enroll(real_db_client, token)).status_code == 401
    foreign = await real_db_client.delete(f"{_TOKENS}/{token_id}", headers=rm_headers(org="b"))
    missing = await real_db_client.delete(f"{_TOKENS}/999999", headers=headers)
    assert foreign.status_code == missing.status_code == 404
    assert await foreign.get_data() == await missing.get_data()


async def test_machine_list_filters_by_status_and_team(
    real_db_client, rm_headers, team_world
) -> None:
    """active, stale, revoked and the team filter each select the right machines."""
    w = team_world
    headers = rm_headers(org="a")
    t1 = await _issue_enrollment_token(real_db_client, headers, label="t1", team_id=w.t["a1"])
    t2 = await _issue_enrollment_token(real_db_client, headers, label="t2", team_id=w.t["a2"])
    t3 = await _issue_enrollment_token(real_db_client, headers, label="t3")
    await _enroll(real_db_client, t1, name="active")
    stale = (await (await _enroll(real_db_client, t2, name="stale")).get_json())["data"]
    revoked = (await (await _enroll(real_db_client, t3, name="revoked")).get_json())["data"]
    await real_db_client.post(f"{_BASE}/machines/{revoked['machine_id']}/revoke", headers=headers)
    _set(
        w,
        "UPDATE ai_sandbox_machines SET last_seen_at = :old WHERE public_id = :p",
        old=datetime.utcnow() - timedelta(minutes=30),
        p=stale["machine_id"],
    )

    async def _statuses(query: str = "") -> dict[str, str]:
        resp = await real_db_client.get(f"{_MACHINES}{query}", headers=headers)
        assert resp.status_code == 200
        return {m["name"]: m["status"] for m in (await resp.get_json())["data"]}

    assert await _statuses() == {"active": "active", "stale": "stale", "revoked": "revoked"}
    assert await _statuses("?status=active") == {"active": "active"}
    assert await _statuses("?status=stale") == {"stale": "stale"}
    assert await _statuses("?status=revoked") == {"revoked": "revoked"}
    assert await _statuses(f"?team_id={w.t['a2']}") == {"stale": "stale"}


async def test_stale_uses_created_at_when_never_seen(
    real_db_client, rm_headers, team_world
) -> None:
    """A machine never seen since creation is stale once its created_at is old."""
    w = team_world
    headers = rm_headers(org="a")
    token = await _issue_enrollment_token(real_db_client, headers, label="x")
    machine = (await (await _enroll(real_db_client, token, name="ghost")).get_json())["data"]
    _set(
        w,
        "UPDATE ai_sandbox_machines SET last_seen_at = NULL, created_at = :old "
        "WHERE public_id = :p",
        old=datetime.utcnow() - timedelta(minutes=20),
        p=machine["machine_id"],
    )
    resp = await real_db_client.get(f"{_MACHINES}?status=stale", headers=headers)
    assert [m["name"] for m in (await resp.get_json())["data"]] == ["ghost"]


async def test_machine_filters_are_validated(real_db_client, rm_headers) -> None:
    """An unknown status or a non-integer team_id is 400 naming the field."""
    headers = rm_headers(org="a")
    bad_status = await real_db_client.get(f"{_MACHINES}?status=zombie", headers=headers)
    bad_team = await real_db_client.get(f"{_MACHINES}?team_id=abc", headers=headers)
    assert bad_status.status_code == bad_team.status_code == 400
    assert (await bad_status.get_json())["field"] == "status"
    assert (await bad_team.get_json())["field"] == "team_id"


async def test_machine_list_paginates(real_db_client, rm_headers) -> None:
    """Pages are bounded and the total counts every matching machine."""
    headers = rm_headers(org="a")
    for n in range(3):
        token = await _issue_enrollment_token(real_db_client, headers, label=f"t{n}")
        await _enroll(real_db_client, token, name=f"m{n}")
    body = await (
        await real_db_client.get(f"{_MACHINES}?limit=2&page=2", headers=headers)
    ).get_json()
    assert len(body["data"]) == 1
    assert body["meta"]["total"] == 3


async def test_revoke_is_idempotent(real_db_client, rm_headers) -> None:
    """Revoking a machine twice answers 200 both times and reports it revoked."""
    headers = rm_headers(org="a")
    token = await _issue_enrollment_token(real_db_client, headers, label="x")
    machine = (await (await _enroll(real_db_client, token)).get_json())["data"]
    url = f"{_BASE}/machines/{machine['machine_id']}/revoke"
    first = await real_db_client.post(url, headers=headers)
    second = await real_db_client.post(url, headers=headers)
    assert first.status_code == second.status_code == 200
    assert (await second.get_json())["data"]["status"] == "revoked"


async def test_foreign_machine_revoke_is_404(real_db_client, rm_headers, team_world) -> None:
    """Another organisation's machine and an unknown id answer identically, and nothing changes."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"), label="x")
    machine = (await (await _enroll(real_db_client, token)).get_json())["data"]
    foreign = await real_db_client.post(
        f"{_BASE}/machines/{machine['machine_id']}/revoke", headers=rm_headers(org="b")
    )
    unknown = await real_db_client.post(
        f"{_BASE}/machines/{_UNKNOWN_UUID}/revoke", headers=rm_headers(org="a")
    )
    assert foreign.status_code == unknown.status_code == 404
    assert await foreign.get_data() == await unknown.get_data()
    assert _rows(w, "ai_sandbox_machines")[0]["revoked_at"] is None


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/enrollment-tokens"),
        ("GET", "/enrollment-tokens"),
        ("DELETE", "/enrollment-tokens/1"),
        ("GET", "/machines"),
        ("POST", f"/machines/{_UNKNOWN_UUID}/revoke"),
    ],
)
async def test_flag_off_hides_machine_routes(
    real_db_client, rm_headers, monkeypatch, method, path
) -> None:
    """With the flag off the new routes answer 404, as the policy routes do."""
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "0")
    resp = await real_db_client.open(
        f"{_BASE}{path}", method=method, headers=rm_headers(org="a"), json={"label": "x"}
    )
    assert resp.status_code == 404
