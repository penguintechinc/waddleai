"""Credential rotation under races, revocation and per-organisation flag changes.

Each race is made deterministic by wrapping one step of the real code path (a promotion or a
store) so that another write lands between two steps. No storage behaviour is mocked.
"""

from datetime import UTC, datetime, timedelta

from services.management.app.api.v1 import ai_sandbox_agent as agent
from tests.unit.management.ai_sandbox_fixtures import (
    _flag_on,  # noqa: F401
    _issue_enrollment_token,
    _rotate,
)
from tests.unit.management.test_ai_sandbox_agent_auth import (
    _NINETY_DAYS,
    _UNAUTHORIZED,
    _enrolled,
    _machine,
    _set,
    _sha,
)


async def _machine_with_pending(client, rm_headers):
    """Enroll one machine and rotate once. Returns ``(machine_id, current, pending)``."""
    token = await _issue_enrollment_token(client, rm_headers(org="a"))
    machine_id, current, _ = await _enrolled(client, token)
    resp = await _rotate(client, current)
    assert resp.status_code == 200
    return machine_id, current, (await resp.get_json())["data"]["credential"]


async def test_superseded_credential_cannot_mint_a_pending_one(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A rotate authenticated with a credential that a promotion has superseded is refused."""
    w = team_world
    machine_id, current, pending = await _machine_with_pending(real_db_client, rm_headers)
    real_store = agent._store_pending

    def _promote_before_store(database, machine_id_, presented, new_hash):
        assert agent._promote(database, machine_id_, _sha(pending), datetime.utcnow())
        return real_store(database, machine_id_, presented, new_hash)

    monkeypatch.setattr(agent, "_store_pending", _promote_before_store)
    resp = await _rotate(real_db_client, current)
    assert resp.status_code == 401
    assert await resp.get_json() == _UNAUTHORIZED
    row = _machine(w, machine_id)
    assert row["credential_hash"] == _sha(pending)
    assert row["pending_credential_hash"] is None


async def test_revoke_between_auth_and_promotion_is_410(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A revoke that lands before promotion answers 410 for the pending credential."""
    w = team_world
    machine_id, _, pending = await _machine_with_pending(real_db_client, rm_headers)
    real_promote = agent._promote

    def _revoke_then_promote(database, machine_id_, presented, now):
        _set(
            w,
            "UPDATE ai_sandbox_machines SET revoked_at = :t WHERE id = :i",
            t=datetime.utcnow(),
            i=machine_id_,
        )
        return real_promote(database, machine_id_, presented, now)

    monkeypatch.setattr(agent, "_promote", _revoke_then_promote)
    resp = await _rotate(real_db_client, pending)
    assert resp.status_code == 410
    assert await resp.get_json() == {"error": "Machine revoked"}


async def test_revoke_between_auth_and_store_is_410_for_current_credential(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A revoke that lands before the pending store answers 410 for the current credential."""
    w = team_world
    machine_id, current, _ = await _machine_with_pending(real_db_client, rm_headers)
    pending_before = _machine(w, machine_id)["pending_credential_hash"]
    real_store = agent._store_pending

    def _revoke_then_store(database, machine_id_, presented, new_hash):
        _set(
            w,
            "UPDATE ai_sandbox_machines SET revoked_at = :t WHERE id = :i",
            t=datetime.utcnow(),
            i=machine_id_,
        )
        return real_store(database, machine_id_, presented, new_hash)

    monkeypatch.setattr(agent, "_store_pending", _revoke_then_store)
    resp = await _rotate(real_db_client, current)
    assert resp.status_code == 410
    assert await resp.get_json() == {"error": "Machine revoked"}
    assert _machine(w, machine_id)["pending_credential_hash"] == pending_before


async def test_promotion_race_loser_is_accepted_when_the_winner_promoted(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """The loser of a promotion race still succeeds, because the winner made its credential current.

    The race is forced: the wrapper performs the real promotion (the winner's write) and then
    reports a lost race to this request. If the loser handling is broken, this fails.
    """
    w = team_world
    machine_id, _, pending = await _machine_with_pending(real_db_client, rm_headers)
    real_promote = agent._promote
    calls: list[bool] = []

    def _winner_then_loser(database, machine_id_, presented, now):
        calls.append(real_promote(database, machine_id_, presented, now))
        return False

    monkeypatch.setattr(agent, "_promote", _winner_then_loser)
    resp = await _rotate(real_db_client, pending)
    assert resp.status_code == 200
    assert calls == [True]
    assert _machine(w, machine_id)["credential_hash"] == _sha(pending)


async def test_rotate_with_pending_promotes_then_issues_a_new_pending(
    real_db_client, rm_headers, team_world
) -> None:
    """Rotating with the pending credential promotes it and stores a fresh pending credential."""
    w = team_world
    machine_id, _, pending = await _machine_with_pending(real_db_client, rm_headers)
    resp = await _rotate(real_db_client, pending)
    assert resp.status_code == 200
    data = (await resp.get_json())["data"]
    assert set(data) == {"credential", "expires_at", "activate_by"}
    assert "promoted" not in data
    row = _machine(w, machine_id)
    assert row["credential_hash"] == _sha(pending)
    assert row["pending_credential_hash"] == _sha(data["credential"])
    assert (await _rotate(real_db_client, data["credential"])).status_code == 200


async def test_activate_by_is_the_current_credential_expiry(
    real_db_client, rm_headers, team_world
) -> None:
    """activate_by is the current credential's expiry: the deadline for using the pending one."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    machine_id, current, _ = await _enrolled(real_db_client, token)
    deadline = datetime.utcnow() + timedelta(hours=1)
    _set(
        w,
        "UPDATE ai_sandbox_machines SET credential_expires_at = :t WHERE public_id = :i",
        t=deadline,
        i=machine_id,
    )
    resp = await _rotate(real_db_client, current)
    data = (await resp.get_json())["data"]
    activate_by = datetime.fromisoformat(data["activate_by"]).replace(tzinfo=None)
    assert abs(activate_by - deadline) < timedelta(seconds=2)
    assert abs(datetime.fromisoformat(data["expires_at"]) - datetime.now(UTC) - _NINETY_DAYS) < (
        timedelta(minutes=5)
    )


async def test_org_flag_turned_off_after_auth_is_503_and_writes_nothing(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """The organisation's flag is checked after authentication, before any write."""
    w = team_world
    machine_id, current, pending = await _machine_with_pending(real_db_client, rm_headers)
    before = _machine(w, machine_id)
    real_flag = agent.is_feature_enabled
    org_key = str(w.org["a"])

    def _flag_by_org(flag, distinct_id="server", default=False):
        if distinct_id == org_key:
            return False
        return real_flag(flag, distinct_id=distinct_id, default=default)

    monkeypatch.setattr(agent, "is_feature_enabled", _flag_by_org)
    resp = await _rotate(real_db_client, pending)
    assert resp.status_code == 503
    assert await resp.get_json() == {"error": "feature_disabled"}
    after = _machine(w, machine_id)
    assert after["credential_hash"] == before["credential_hash"]
    assert after["pending_credential_hash"] == before["pending_credential_hash"]
    assert after["last_seen_at"] == before["last_seen_at"]
