"""Machine-facing enrollment and credential routes, and the ``require_machine`` gate.

Every test runs against the ``team_world`` database, file-backed SQLite, with no mocks for
storage, claims, promotion or revocation. Secrets are checked against captured logs.
"""

import asyncio
import hashlib
import logging
import threading
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from tests.unit.management.ai_sandbox_fixtures import (
    _AGENT,
    _BASE,
    _enroll,
    _flag_on,  # noqa: F401
    _issue_enrollment_token,
    _rotate,
    _rows,
)

_NINETY_DAYS = timedelta(days=90)
_UNAUTHORIZED = {"error": "Invalid machine credential"}
_BAD_ENROLLMENT = {"error": "Invalid enrollment token"}


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _set(w, sql: str, **params) -> None:
    with w.db.engine.begin() as conn:
        conn.execute(text(sql), params)


def _machine(w, machine_id: str) -> dict:
    return next(r for r in _rows(w, "ai_sandbox_machines") if r["public_id"] == machine_id)


async def _enrolled(client, token: str, name: str = "box-1") -> tuple[str, str, dict]:
    """Enroll one machine and return ``(machine_id, credential, response data)``."""
    resp = await _enroll(client, token, name=name)
    assert resp.status_code == 201, await resp.get_data()
    data = (await resp.get_json())["data"]
    return data["machine_id"], data["credential"], data


async def test_enroll_returns_credential_and_inherits_org_and_team(
    real_db_client, rm_headers, team_world
) -> None:
    """Enroll returns the id, credential and expiry; the machine takes the token org and team."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"), team_id=w.t["a1"])
    machine_id, credential, data = await _enrolled(real_db_client, token)
    assert set(data) == {"machine_id", "credential", "expires_at"}
    assert credential.startswith(f"wasm_{machine_id}.")
    expires = datetime.fromisoformat(data["expires_at"])
    assert abs((expires - datetime.utcnow()) - _NINETY_DAYS) < timedelta(minutes=5)
    row = _machine(w, machine_id)
    assert row["organization_id"] == w.org["a"]
    assert row["team_id"] == w.t["a1"]
    assert row["credential_hash"] == _sha(credential)
    assert row["pending_credential_hash"] is None
    assert credential not in repr(row)


async def test_enrollment_token_is_single_use(real_db_client, rm_headers) -> None:
    """The second use of an enrollment token is 401, with the same body as any bad token."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    assert (await _enroll(real_db_client, token)).status_code == 201
    second = await _enroll(real_db_client, token)
    assert second.status_code == 401
    assert await second.get_json() == _BAD_ENROLLMENT


@pytest.mark.parametrize("kind", ["expired", "revoked", "unknown", "malformed", "missing"])
async def test_expired_or_revoked_token_is_401(
    real_db_client, rm_headers, team_world, kind
) -> None:
    """Every bad enrollment token gives one 401 body, so a caller cannot tell which failed."""
    w = team_world
    headers = rm_headers(org="a")
    if kind == "expired":
        token = await _issue_enrollment_token(real_db_client, headers)
        _set(
            w,
            "UPDATE ai_sandbox_enrollment_tokens SET expires_at = :t",
            t=datetime.utcnow() - timedelta(seconds=1),
        )
    elif kind == "revoked":
        token = await _issue_enrollment_token(real_db_client, headers)
        token_id = _rows(w, "ai_sandbox_enrollment_tokens")[0]["id"]
        await real_db_client.delete(f"{_BASE}/enrollment-tokens/{token_id}", headers=headers)
    elif kind == "unknown":
        token = "wase_" + "a" * 43
    elif kind == "malformed":
        token = "not-a-token"  # noqa: S105 -- a deliberately malformed value
    else:
        token = None
    if token is None:
        resp = await real_db_client.post(
            f"{_AGENT}/enroll", json={"name": "a", "platform": "b", "module_version": "c"}
        )
    else:
        resp = await _enroll(real_db_client, token)
    assert resp.status_code == 401
    assert await resp.get_json() == _BAD_ENROLLMENT


async def test_bad_body_is_400_and_leaves_token_unused(
    real_db_client, rm_headers, team_world
) -> None:
    """A refused enrollment body answers 400 and does not spend the token."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    resp = await real_db_client.post(
        f"{_AGENT}/enroll",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "", "platform": "linux", "module_version": "1"},
    )
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "name"
    assert _rows(w, "ai_sandbox_enrollment_tokens")[0]["used_at"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"name": "a", "platform": "b"},
        {"name": "a", "platform": "b", "module_version": "c" * 256},
        {"name": True, "platform": "b", "module_version": "c"},
        {"name": "a\x00", "platform": "b", "module_version": "c"},
    ],
)
async def test_enroll_body_is_validated(real_db_client, rm_headers, body) -> None:
    """Missing, too long, boolean and control-character fields are refused with 400."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    resp = await real_db_client.post(
        f"{_AGENT}/enroll", headers={"Authorization": f"Bearer {token}"}, json=body
    )
    assert resp.status_code == 400
    assert "field" in await resp.get_json()


async def test_failed_machine_insert_leaves_token_unused(
    real_db_client, rm_headers, team_world
) -> None:
    """A real driver error on the machine insert rolls back the claim: the token stays unused."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    with w.db.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE ai_sandbox_machines")
    resp = await _enroll(real_db_client, token)
    assert resp.status_code == 503
    assert _rows(w, "ai_sandbox_enrollment_tokens")[0]["used_at"] is None


async def test_duplicate_machine_id_is_409_and_token_unused(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A real UNIQUE violation on public_id is a clean 409 and the second token is not spent."""
    from services.management.app.api.v1 import ai_sandbox_agent

    w = team_world
    fixed = uuid.UUID("11111111-2222-4333-8444-555555555555")
    monkeypatch.setattr(ai_sandbox_agent, "_new_public_id", lambda: str(fixed))
    headers = rm_headers(org="a")
    first = await _issue_enrollment_token(real_db_client, headers)
    assert (await _enroll(real_db_client, first)).status_code == 201
    second = await _issue_enrollment_token(real_db_client, headers)
    resp = await _enroll(real_db_client, second)
    assert resp.status_code == 409
    assert len(_rows(w, "ai_sandbox_machines")) == 1
    unused = [r for r in _rows(w, "ai_sandbox_enrollment_tokens") if r["used_at"] is None]
    assert len(unused) == 1


async def test_team_deleted_before_enroll_is_refused_and_token_unused(
    real_db_client, rm_headers, team_world
) -> None:
    """A team that vanished under a live token refuses the enrollment cleanly, token unspent."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"), team_id=w.t["a2"])
    _set(w, "DELETE FROM teams WHERE id = :t", t=w.t["a2"])
    resp = await _enroll(real_db_client, token)
    assert resp.status_code == 409
    assert _rows(w, "ai_sandbox_machines") == []
    assert _rows(w, "ai_sandbox_enrollment_tokens")[0]["used_at"] is None


async def test_concurrent_enroll_creates_one_machine(
    real_db_client, rm_headers, team_world, flask_app
) -> None:
    """Eight threads race one token over separate connections: one machine, one success."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    barrier = threading.Barrier(8)
    statuses: list[int] = []
    lock = threading.Lock()

    def _attempt() -> None:
        async def _go() -> int:
            async with flask_app.test_client() as client:
                resp = await _enroll(client, token, name="racer")
                return resp.status_code

        barrier.wait()
        status = asyncio.run(_go())
        with lock:
            statuses.append(status)

    threads = [threading.Thread(target=_attempt) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert sorted(statuses).count(201) == 1
    assert all(s in (201, 401, 503) for s in statuses), statuses
    assert len(_rows(w, "ai_sandbox_machines")) == 1


async def test_flag_off_is_503_not_401(real_db_client, rm_headers, monkeypatch) -> None:
    """With the flag off the agent routes answer 503 feature_disabled, whatever the credential."""
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "0")
    token = "wase_" + "a" * 43
    cases = [
        await real_db_client.post(f"{_AGENT}/enroll", json={}),
        await _enroll(real_db_client, token),
        await _rotate(real_db_client, "wasm_bad.credential"),
        await real_db_client.post(f"{_AGENT}/credential/rotate"),
    ]
    for resp in cases:
        assert resp.status_code == 503
        assert await resp.get_json() == {"error": "feature_disabled"}


async def test_old_credential_works_until_new_one_used(real_db_client, rm_headers) -> None:
    """Rotation keeps the current credential valid until the new one is first used."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, old, _ = await _enrolled(real_db_client, token)
    rotated = await _rotate(real_db_client, old)
    assert rotated.status_code == 200
    new = (await rotated.get_json())["data"]["credential"]
    assert new != old
    newer = (await (await _rotate(real_db_client, old)).get_json())["data"]["credential"]
    assert (await _rotate(real_db_client, newer)).status_code == 200  # promotes the newest
    assert (await _rotate(real_db_client, old)).status_code == 401  # old is now dead
    assert (await _rotate(real_db_client, new)).status_code == 401  # replaced pending is dead


async def test_rotate_response_expiry_is_ninety_days(real_db_client, rm_headers) -> None:
    """The rotate response carries an expiry 90 days ahead."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, credential, _ = await _enrolled(real_db_client, token)
    data = (await (await _rotate(real_db_client, credential)).get_json())["data"]
    expires = datetime.fromisoformat(data["expires_at"])
    assert abs((expires - datetime.utcnow()) - _NINETY_DAYS) < timedelta(minutes=5)


async def test_rotating_twice_replaces_the_pending_credential(
    real_db_client, rm_headers, team_world
) -> None:
    """A second rotation replaces the pending credential; the first pending one is refused."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    machine_id, cred1, _ = await _enrolled(real_db_client, token)
    cred2 = (await (await _rotate(real_db_client, cred1)).get_json())["data"]["credential"]
    cred3 = (await (await _rotate(real_db_client, cred1)).get_json())["data"]["credential"]
    assert _machine(w, machine_id)["pending_credential_hash"] == _sha(cred3)
    assert (await _rotate(real_db_client, cred2)).status_code == 401
    assert (await _rotate(real_db_client, cred3)).status_code == 200


async def test_promotion_sets_hash_clears_pending_and_resets_expiry(
    real_db_client, rm_headers, team_world
) -> None:
    """Using the pending credential promotes it: pending clears, expiry moves to now + 90 days."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    machine_id, cred1, _ = await _enrolled(real_db_client, token)
    cred2 = (await (await _rotate(real_db_client, cred1)).get_json())["data"]["credential"]
    _set(
        w,
        "UPDATE ai_sandbox_machines SET credential_expires_at = :t",
        t=datetime.utcnow() + timedelta(days=1),
    )
    assert (await _rotate(real_db_client, cred2)).status_code == 200
    row = _machine(w, machine_id)
    assert row["credential_hash"] == _sha(cred2)
    assert row["pending_credential_hash"] is None
    assert abs((row["credential_expires_at"] - datetime.utcnow()) - _NINETY_DAYS) < timedelta(
        minutes=5
    )


async def test_concurrent_promotion_both_succeed(
    real_db_client, rm_headers, team_world, flask_app
) -> None:
    """Two requests that race to promote the same pending credential both succeed."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, cred1, _ = await _enrolled(real_db_client, token)
    pending = (await (await _rotate(real_db_client, cred1)).get_json())["data"]["credential"]
    barrier = threading.Barrier(2)
    statuses: list[int] = []
    lock = threading.Lock()

    def _attempt() -> None:
        async def _go() -> int:
            async with flask_app.test_client() as client:
                return (await _rotate(client, pending)).status_code

        barrier.wait()
        status = asyncio.run(_go())
        with lock:
            statuses.append(status)

    threads = [threading.Thread(target=_attempt) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert statuses == [200, 200]


async def test_pending_credential_refused_after_its_expiry(
    real_db_client, rm_headers, team_world
) -> None:
    """A pending credential is accepted only while credential_expires_at has not passed."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, cred1, _ = await _enrolled(real_db_client, token)
    cred2 = (await (await _rotate(real_db_client, cred1)).get_json())["data"]["credential"]
    _set(
        w,
        "UPDATE ai_sandbox_machines SET credential_expires_at = :t",
        t=datetime.utcnow() - timedelta(minutes=1),
    )
    assert (await _rotate(real_db_client, cred2)).status_code == 401
    assert (await _rotate(real_db_client, cred1)).status_code == 401


async def test_expired_credential_is_401(real_db_client, rm_headers, team_world) -> None:
    """A correct but expired credential is 401, not 410."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, credential, _ = await _enrolled(real_db_client, token)
    _set(
        w,
        "UPDATE ai_sandbox_machines SET credential_expires_at = :t",
        t=datetime.utcnow() - timedelta(seconds=5),
    )
    assert (await _rotate(real_db_client, credential)).status_code == 401


async def test_revoked_machine_is_410(real_db_client, rm_headers, team_world) -> None:
    """A correct credential for a revoked machine is 410; a wrong secret for it is still 401."""
    headers = rm_headers(org="a")
    token = await _issue_enrollment_token(real_db_client, headers)
    machine_id, credential, _ = await _enrolled(real_db_client, token)
    await real_db_client.post(f"{_BASE}/machines/{machine_id}/revoke", headers=headers)
    gone = await _rotate(real_db_client, credential)
    assert gone.status_code == 410
    forged = f"wasm_{machine_id}.{'b' * 43}"
    assert (await _rotate(real_db_client, forged)).status_code == 401


async def test_unknown_and_wrong_credentials_are_401(real_db_client, rm_headers) -> None:
    """Unknown ids, wrong secrets and non-credentials all give the same 401 body."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, credential, _ = await _enrolled(real_db_client, token)
    wrong_secret = credential[:-1] + ("A" if credential[-1] != "A" else "B")
    cases = [
        f"wasm_{uuid.uuid4()}.{'a' * 43}",
        wrong_secret,
        "not-a-credential",
        "",
    ]
    for raw in cases:
        resp = await _rotate(real_db_client, raw)
        assert resp.status_code == 401
        assert await resp.get_json() == _UNAUTHORIZED


async def test_machine_credential_rejected_by_user_routes(real_db_client, rm_headers) -> None:
    """A machine credential is not a user token: every user-facing route refuses it with 401."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, credential, _ = await _enrolled(real_db_client, token)
    for path in ("/api/v1/users", "/api/v1/ai-sandbox/policies", "/api/v1/ai-sandbox/machines"):
        resp = await real_db_client.get(path, headers={"Authorization": f"Bearer {credential}"})
        assert resp.status_code == 401, path


async def test_user_jwt_rejected_by_agent_routes(real_db_client, user_token) -> None:
    """A user JWT is not a machine credential or an enrollment token: both agent routes give 401."""
    headers = {"Authorization": f"Bearer {user_token}"}
    enrolled = await real_db_client.post(
        f"{_AGENT}/enroll",
        headers=headers,
        json={"name": "a", "platform": "b", "module_version": "c"},
    )
    rotated = await real_db_client.post(f"{_AGENT}/credential/rotate", headers=headers, json={})
    assert enrolled.status_code == rotated.status_code == 401


async def test_last_seen_is_written_at_most_once_a_minute(
    real_db_client, rm_headers, team_world
) -> None:
    """Authenticated requests touch last_seen_at only when it is more than a minute old."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    machine_id, credential, _ = await _enrolled(real_db_client, token)
    first = _machine(w, machine_id)["last_seen_at"]
    await _rotate(real_db_client, credential)
    assert _machine(w, machine_id)["last_seen_at"] == first
    _set(
        w,
        "UPDATE ai_sandbox_machines SET last_seen_at = :t",
        t=datetime.utcnow() - timedelta(minutes=2),
    )
    await _rotate(real_db_client, credential)
    assert _machine(w, machine_id)["last_seen_at"] > datetime.utcnow() - timedelta(minutes=1)


async def test_require_machine_sets_plain_machine_context_only(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """The gate sets g.machine without hashes and never sets g.user."""
    from quart import g, jsonify

    from services.management.app.api.v1.ai_sandbox_agent import require_machine

    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, credential, _ = await _enrolled(real_db_client, token)

    from quart import Quart

    probe = Quart("machine_probe")

    @probe.route("/probe", methods=["GET"])
    @require_machine
    async def _probe():
        return jsonify({"machine": dict(g.machine), "has_user": hasattr(g, "user")})

    async with probe.test_client() as client:
        resp = await client.get("/probe", headers={"Authorization": f"Bearer {credential}"})
    body = await resp.get_json()
    assert resp.status_code == 200
    assert body["has_user"] is False
    assert "credential_hash" not in body["machine"]
    assert "pending_credential_hash" not in body["machine"]
    assert body["machine"]["organization_id"] == team_world.org["a"]


async def test_credential_never_logged(real_db_client, rm_headers, caplog) -> None:
    """Enrollment, rotation, promotion and refusal never log a token or credential."""
    caplog.set_level(logging.DEBUG)
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, credential, _ = await _enrolled(real_db_client, token)
    rotated = (await (await _rotate(real_db_client, credential)).get_json())["data"]["credential"]
    await _rotate(real_db_client, rotated)
    await _enroll(real_db_client, token)
    await _rotate(real_db_client, "wasm_nope." + "z" * 43)
    rendered = caplog.text + "".join(r.getMessage() for r in caplog.records)
    for secret in (token, credential, rotated):
        assert secret not in rendered
        assert _sha(secret) not in rendered
