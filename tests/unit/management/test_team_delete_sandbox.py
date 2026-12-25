"""Deleting a team that has AI sandbox rows (sandbox ruling, task 2 fix round).

Real SQLite with ``PRAGMA foreign_keys=ON`` so the ``ON DELETE RESTRICT`` foreign keys on
machines, tokens and policies are enforced as they are on Postgres. No mocks: the race test
injects the competing row through the same connection the delete uses, because SQLite allows
only one writer while the delete's transaction is open.
"""

from datetime import datetime

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from services.management.app.models_ai_sandbox import AISandboxMachine
from services.management.app.services import teams as team_svc
from services.management.app.services.teams import TeamError, delete_team

_NOW = datetime(2026, 12, 24, 12, 0, 0)


@pytest.fixture
def fk_world(team_world):
    """``team_world`` with foreign-key enforcement on every new connection."""
    db = team_world.db

    @event.listens_for(db.engine, "connect")
    def _enable_fk(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    db.engine.dispose()  # drop pooled connections opened before the listener existed
    return team_world


def _machine(w, team_key: str, *, revoked: bool, public_id: str) -> int:
    """Insert an enrolled machine in ``team_key``; revoked or live."""
    return int(
        w.db.ai_sandbox_machines.insert(
            public_id=public_id,
            organization_id=w.org["a"],
            team_id=w.t[team_key],
            name=public_id,
            platform="linux",
            module_version="1",
            credential_hash="c" * 64,
            credential_expires_at=_NOW,
            revoked_at=_NOW if revoked else None,
            created_at=_NOW,
        )
    )


def _token(w, team_key: str, *, digest: str, used: bool) -> None:
    """Insert an enrollment token for ``team_key``; used or unused."""
    w.db.ai_sandbox_enrollment_tokens.insert(
        organization_id=w.org["a"],
        team_id=w.t[team_key],
        token_hash=digest,
        label=digest,
        expires_at=_NOW,
        used_at=_NOW if used else None,
        created_at=_NOW,
    )
    w.db.commit()


def _policy(w, team_key: str, *, revision: int) -> int:
    """Insert the team-scope sandbox policy for ``team_key``."""
    return int(
        w.db.ai_sandbox_policies.insert(
            scope_type="team",
            scope_key=f"team:{w.t[team_key]}",
            organization_id=w.org["a"],
            team_id=w.t[team_key],
            document={"egress": ["example.com"]},
            revision=revision,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )


def _seed_quotas(w) -> None:
    """Give team a1 a sub-pool and one member a private reservation."""
    w.db.quota_team_pool.insert(
        team_id=w.t["a1"], organization_id=w.org["a"], pool_credits=100, shared_buffer_credits=10
    )
    w.db.quota_user_reservation.insert(
        team_id=w.t["a1"], user_id=w.u["mia"], organization_id=w.org["a"], guaranteed_credits=5
    )
    w.db.commit()


def _snapshot(w) -> dict:
    """Everything a failed delete must leave exactly as it was."""
    db = w.db
    return {
        "teams": sorted(int(r.id) for r in db(db.teams.id == w.t["a1"]).select()),
        "members": sorted(
            int(r.user_id) for r in db(db.team_members.team_id == w.t["a1"]).select()
        ),
        "keys": sorted(
            (r.key_id, r.team_id) for r in db(db.api_keys.team_id == w.t["a1"]).select()
        ),
        "pool": sorted(
            int(r.pool_credits) for r in db(db.quota_team_pool.team_id == w.t["a1"]).select()
        ),
        "reservations": sorted(
            int(r.guaranteed_credits)
            for r in db(db.quota_user_reservation.team_id == w.t["a1"]).select()
        ),
        "tokens": sorted(
            r.token_hash for r in db(db.ai_sandbox_enrollment_tokens.team_id == w.t["a1"]).select()
        ),
        "policies": sorted(
            int(r.revision) for r in db(db.ai_sandbox_policies.team_id == w.t["a1"]).select()
        ),
        "machines": sorted(
            (int(r.id), r.team_id)
            for r in db(db.ai_sandbox_machines.organization_id == w.org["a"]).select()
        ),
        "revisions": int(db(db.ai_sandbox_policy_revisions.id > 0).count()),
    }


def _add_key(w, user: str, team_key: str, key_id: str) -> None:
    """Insert an api_keys row for ``user`` bound to ``team_key``."""
    w.db.api_keys.insert(
        key_id=key_id,
        key_hash="h",
        user_id=w.u[user],
        organization_id=w.org["a"],
        name=key_id,
        enabled=True,
        team_id=w.t[team_key],
    )
    w.db.commit()


def test_live_machine_blocks_delete_with_409_and_changes_nothing(fk_world) -> None:
    """A live (unrevoked) machine stops the delete before any row is touched."""
    w = fk_world
    _add_key(w, "mia", "a1", "k-mia")
    _seed_quotas(w)
    _policy(w, "a1", revision=2)
    _token(w, "a1", digest="t-unused", used=False)
    _machine(w, "a1", revoked=False, public_id="live-1")
    before = _snapshot(w)

    with pytest.raises(TeamError) as exc:
        delete_team(w.db, w.db.teams[w.t["a1"]])

    assert exc.value.status == 409
    assert "1" in str(exc.value) and "revoke" in str(exc.value).lower()
    assert _snapshot(w) == before
    assert w.db(w.db.ai_sandbox_policy_revisions.policy_id > 0).count() == 0


def test_revoked_machine_used_token_and_policy_delete_cleanly(fk_world) -> None:
    """Revoked machines are detached, tokens and the policy go, audit history survives."""
    w = fk_world
    machine_id = _machine(w, "a1", revoked=True, public_id="old-1")
    w.db.ai_sandbox_audit_events.insert(
        machine_id=machine_id,
        organization_id=w.org["a"],
        event_id="evt-1",
        occurred_at=_NOW,
        sandbox_id="sb-1",
        allowed=True,
        received_at=_NOW,
    )
    _token(w, "a1", digest="t-used", used=True)
    _token(w, "a1", digest="t-unused", used=False)
    policy_id = _policy(w, "a1", revision=3)
    _add_key(w, "mia", "a1", "k-mia")
    _seed_quotas(w)

    delete_team(w.db, w.db.teams[w.t["a1"]])

    db = w.db
    assert db.teams[w.t["a1"]] is None
    assert db(db.team_members.team_id == w.t["a1"]).count() == 0
    assert db(db.quota_team_pool.team_id == w.t["a1"]).count() == 0
    assert db(db.ai_sandbox_enrollment_tokens.team_id > 0).count() == 0
    assert db.ai_sandbox_policies[policy_id] is None
    machine = db.ai_sandbox_machines[machine_id]
    assert machine is not None and machine.team_id is None
    assert db(db.ai_sandbox_audit_events.machine_id == machine_id).count() == 1
    (tomb,) = db(db.ai_sandbox_policy_revisions.policy_id == policy_id).select()
    assert (tomb.revision, tomb.deleted, tomb.changed_by) == (4, True, None)
    assert (tomb.organization_id, tomb.scope_key) == (w.org["a"], f"team:{w.t['a1']}")
    assert tomb.document == {"egress": ["example.com"]}
    assert db(db.api_keys.key_id == "k-mia").select().first().team_id is None


def test_team_without_sandbox_rows_deletes_as_before(fk_world) -> None:
    """No sandbox rows: no revision is written and the old behaviour is unchanged."""
    w = fk_world
    _add_key(w, "mia", "a1", "k-mia")
    stale = delete_team(w.db, w.db.teams[w.t["a1"]])
    assert set(stale) == {w.u[n] for n in ("olive", "adam", "mia", "vic")}
    assert w.db.teams[w.t["a1"]] is None
    assert w.db(w.db.ai_sandbox_policy_revisions.revision > 0).count() == 0


def test_live_machine_enrolled_during_delete_rolls_back_everything(fk_world, monkeypatch) -> None:
    """A machine that appears between the checks stops the delete; keys, members and quotas stay."""
    w = fk_world
    _add_key(w, "mia", "a1", "k-mia")
    _seed_quotas(w)
    _policy(w, "a1", revision=2)
    _token(w, "a1", digest="t-race", used=False)
    _machine(w, "a1", revoked=True, public_id="old-2")
    real_count = team_svc._live_machine_count
    calls = {"n": 0}

    def racing_count(conn, team_id):
        """Second check: a competing enrollment lands on the same connection."""
        calls["n"] += 1
        if calls["n"] == 2:
            conn.execute(
                AISandboxMachine.__table__.insert().values(
                    public_id="raced",
                    organization_id=w.org["a"],
                    team_id=team_id,
                    name="raced",
                    platform="linux",
                    module_version="1",
                    credential_hash="d" * 64,
                    credential_expires_at=_NOW,
                    created_at=_NOW,
                )
            )
        return real_count(conn, team_id)

    monkeypatch.setattr(team_svc, "_live_machine_count", racing_count)
    before = _snapshot(w)

    with pytest.raises(TeamError) as exc:
        delete_team(w.db, w.db.teams[w.t["a1"]])

    assert exc.value.status == 409
    after = _snapshot(w)
    for key in ("teams", "members", "keys", "pool", "reservations", "tokens", "policies"):
        assert after[key] == before[key], key


async def test_route_answers_409_while_a_machine_is_live(
    fk_world, real_db_client, team_headers
) -> None:
    """DELETE /teams/<id> turns the TeamError into a 409 and leaves the team intact."""
    w = fk_world
    _add_key(w, "mia", "a1", "k-mia")
    _machine(w, "a1", revoked=False, public_id="live-route")
    before = _snapshot(w)

    resp = await real_db_client.open(
        f"/api/v1/teams/{w.t['a1']}", method="DELETE", headers=team_headers("olive")
    )

    assert resp.status_code == 409
    assert "revoke" in (await resp.get_json())["error"].lower()
    assert _snapshot(w) == before


def test_final_delete_failure_rolls_back_every_write(fk_world) -> None:
    """A failing ``DELETE FROM teams`` leaves every sandbox, key, member and quota row unchanged."""
    w = fk_world
    _add_key(w, "mia", "a1", "k-mia")
    _seed_quotas(w)
    _policy(w, "a1", revision=2)
    _token(w, "a1", digest="t-unused", used=False)
    machine_id = _machine(w, "a1", revoked=True, public_id="old-3")
    before = _snapshot(w)

    def _fail_final_delete(conn, cursor, statement, params, context, executemany):
        """Fail the last statement of delete_team, after every earlier write has run."""
        if statement.lstrip().upper().startswith("DELETE FROM TEAMS"):
            raise IntegrityError(statement, params, Exception("forced failure"))

    event.listen(w.db.engine, "before_cursor_execute", _fail_final_delete)
    try:
        with pytest.raises(TeamError) as exc:
            delete_team(w.db, w.db.teams[w.t["a1"]])
    finally:
        event.remove(w.db.engine, "before_cursor_execute", _fail_final_delete)

    assert exc.value.status == 409
    assert "retry" in str(exc.value).lower()
    after = _snapshot(w)
    assert after == before
    assert w.db.ai_sandbox_machines[machine_id].team_id == w.t["a1"]
    assert w.db(w.db.ai_sandbox_policy_revisions.policy_id > 0).count() == 0


def test_delete_records_the_actor_on_the_tombstone(fk_world) -> None:
    """The caller's user id becomes ``changed_by`` on the deleted revision."""
    w = fk_world
    policy_id = _policy(w, "a1", revision=1)
    delete_team(w.db, w.db.teams[w.t["a1"]], changed_by=w.u["olive"])
    (tomb,) = w.db(w.db.ai_sandbox_policy_revisions.policy_id == policy_id).select()
    assert (tomb.revision, tomb.deleted, tomb.changed_by) == (2, True, w.u["olive"])


def test_recreating_a_deleted_team_scope_continues_after_its_tombstone(fk_world) -> None:
    """The team tombstone (revision 4) counts, so a recreate of the scope is revision 5."""
    from services.management.app.api.v1.ai_sandbox_policies import _write_policy

    w = fk_world
    _policy(w, "a1", revision=3)
    delete_team(w.db, w.db.teams[w.t["a1"]])
    status, policy = _write_policy(
        w.db,
        scope_type="team",
        scope_key=f"team:{w.t['a1']}",
        organization_id=w.org["a"],
        team_id=None,
        document={"egress": ["example.com"]},
        expected_revision=None,
        actor=None,
    )
    assert status == 201
    assert policy is not None and policy["revision"] == 5
