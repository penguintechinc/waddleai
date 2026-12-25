"""Adapter behaviour for the AI sandbox MCP admin tools, on a real SQLite schema.

Every test here runs against real model tables (no mocks). A test names one behaviour and
is written so that breaking that behaviour makes it fail.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy import event

from services.management.app.models_sqlalchemy import Base
from shared.ai_sandbox import PolicyError
from shared.mcp.ai_sandbox_adapter import DbAiSandboxAdminService
from shared.mcp.ai_sandbox_errors import (
    AiSandboxConflictError,
    AiSandboxNotFoundError,
    AiSandboxStoredPolicyError,
    is_expected_conflict,
)
from tests.unit.mcp.ai_sandbox_world import (
    ADMIN_USER_ID,
    GOOD_DOC,
    World,
    expected_effective,
    insert_raw_policy,
    seed_world,
)


def _tbl(name: str) -> sa.Table:
    return Base.metadata.tables[name]


@pytest.fixture
def world(real_schema_db) -> World:
    """A seeded real-schema world."""
    return seed_world(real_schema_db)


@pytest.fixture
def service(world) -> DbAiSandboxAdminService:
    """A fixture."""
    return DbAiSandboxAdminService(world.db)


def _org_doc(port: int) -> dict:
    doc = {k: v for k, v in GOOD_DOC.items()}
    doc["network"] = {
        "endpoints": [
            {
                "host": "git.example.com",
                "port": port,
                "binaries": ["/usr/bin/git"],
                "allow_private": False,
            }
        ]
    }
    return doc


async def _put_org(service, org_id: int, document: dict, expected: int | None = None):
    return await service.manage_policy(
        action="put",
        scope_type="org",
        org_id=org_id,
        team_id=None,
        document=document,
        expected_revision=expected,
        actor=ADMIN_USER_ID,
    )


async def test_policy_put_appends_revisions_and_delete_writes_tombstone(service, world) -> None:
    """Policy put appends revisions and delete writes tombstone."""
    first = await _put_org(service, world.org_a, GOOD_DOC)
    assert first["policy"]["revision"] == 1
    second = await _put_org(service, world.org_a, _org_doc(8443), expected=1)
    assert second["policy"]["revision"] == 2
    deleted = await service.manage_policy(
        action="delete",
        scope_type="org",
        org_id=world.org_a,
        team_id=None,
        document=None,
        expected_revision=2,
        actor=ADMIN_USER_ID,
    )
    assert deleted == {
        "action": "deleted",
        "scope_key": f"org:{world.org_a}",
        "revision": 3,
    }
    rev = _tbl("ai_sandbox_policy_revisions")
    with world.db.engine.connect() as conn:
        rows = conn.execute(
            sa.select(rev.c.revision, rev.c.deleted, rev.c.changed_by)
            .where(rev.c.scope_key == f"org:{world.org_a}")
            .order_by(rev.c.revision)
        ).all()
    assert [(r.revision, r.deleted, r.changed_by) for r in rows] == [
        (1, False, ADMIN_USER_ID),
        (2, False, ADMIN_USER_ID),
        (3, True, ADMIN_USER_ID),
    ]


async def test_stale_expected_revision_is_a_conflict(service, world) -> None:
    """Stale expected revision is a conflict."""
    await _put_org(service, world.org_a, GOOD_DOC)
    with pytest.raises(AiSandboxConflictError):
        await _put_org(service, world.org_a, _org_doc(8443), expected=5)


async def test_invalid_document_raises_policy_error_with_path(service, world) -> None:
    """Invalid document raises policy error with path."""
    with pytest.raises(PolicyError) as info:
        await _put_org(service, world.org_a, {"version": 1, "bogus": True})
    assert info.value.path == "bogus"
    with world.db.engine.connect() as conn:
        count = conn.execute(sa.select(sa.func.count()).select_from(_tbl("ai_sandbox_policies")))
        assert count.scalar_one() == 0


async def test_effective_policy_matches_shared_functions(service, world) -> None:
    """Effective policy matches shared functions."""
    await _put_org(service, world.org_a, GOOD_DOC)
    out = await service.effective_policy(org_id=world.org_a, team_id=None)
    assert out["document"] == expected_effective([GOOD_DOC])
    assert isinstance(out["etag"], str) and out["etag"]
    assert isinstance(out["unset_fields"], list)


async def test_stored_unparseable_policy_raises_instead_of_being_skipped(service, world) -> None:
    """Stored unparseable policy raises instead of being skipped."""
    insert_raw_policy(world.db, f"org:{world.org_a}", {"version": 99}, world.org_a)
    with pytest.raises(AiSandboxStoredPolicyError) as info:
        await service.effective_policy(org_id=world.org_a, team_id=None)
    assert f"org:{world.org_a}" in str(info.value)


async def test_stop_is_accepted_and_keeps_the_first_requester(service, world) -> None:
    """Stop is accepted and keeps the first requester."""
    first = await service.stop_sandbox(machine_id=world.machine_a, sandbox_id="sbx-1", actor=7)
    second = await service.stop_sandbox(machine_id=world.machine_a, sandbox_id="sbx-1", actor=9)
    assert first["status"] == "accepted"
    assert second["status"] == "accepted"
    inst = _tbl("ai_sandbox_instances")
    with world.db.engine.connect() as conn:
        row = conn.execute(
            sa.select(inst.c.stop_requested_by, inst.c.stop_requested_at).where(
                inst.c.sandbox_id == "sbx-1"
            )
        ).one()
    assert row.stop_requested_by == 7
    assert row.stop_requested_at is not None


async def test_stop_on_stopped_sandbox_is_a_conflict(service, world) -> None:
    """Stop on stopped sandbox is a conflict."""
    inst = _tbl("ai_sandbox_instances")
    with world.db.engine.begin() as conn:
        conn.execute(inst.update().values(state="stopped"))
    with pytest.raises(AiSandboxConflictError):
        await service.stop_sandbox(machine_id=world.machine_a, sandbox_id="sbx-1", actor=7)


async def test_stop_unknown_machine_or_sandbox_is_not_found(service, world) -> None:
    """Stop unknown machine or sandbox is not found."""
    with pytest.raises(AiSandboxNotFoundError):
        await service.stop_sandbox(
            machine_id="33333333-3333-4333-8333-333333333333", sandbox_id="sbx-1", actor=7
        )
    with pytest.raises(AiSandboxNotFoundError):
        await service.stop_sandbox(machine_id=world.machine_a, sandbox_id="missing", actor=7)


async def test_stop_locks_the_machine_row_before_any_read(service, world) -> None:
    """Stop locks the machine row before any read."""
    statements: list[str] = []

    def capture(conn, cursor, statement, params, context, executemany) -> None:
        statements.append(statement.lstrip().split(None, 1)[0].upper())

    engine = world.db.engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        await service.stop_sandbox(machine_id=world.machine_a, sandbox_id="sbx-1", actor=7)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert statements[0] == "UPDATE"


async def test_revoke_is_idempotent_and_keeps_the_first_timestamp(service, world) -> None:
    """Revoke is idempotent and keeps the first timestamp."""
    first = await service.revoke_machine(machine_id=world.machine_b, actor=7)
    assert first["machine_id"] == world.machine_b
    m = _tbl("ai_sandbox_machines")

    def stamp() -> object:
        with world.db.engine.connect() as conn:
            return conn.execute(
                sa.select(m.c.revoked_at).where(m.c.public_id == world.machine_b)
            ).scalar_one()

    before = stamp()
    again = await service.revoke_machine(machine_id=world.machine_b, actor=7)
    assert again["machine_id"] == world.machine_b
    assert stamp() == before


async def test_revoke_unknown_machine_is_not_found(service) -> None:
    """Revoke unknown machine is not found."""
    with pytest.raises(AiSandboxNotFoundError):
        await service.revoke_machine(machine_id="44444444-4444-4444-8444-444444444444", actor=7)


async def test_stop_on_revoked_machine_is_a_conflict(service, world) -> None:
    """Stop on revoked machine is a conflict."""
    await service.revoke_machine(machine_id=world.machine_a, actor=7)
    with pytest.raises(AiSandboxConflictError):
        await service.stop_sandbox(machine_id=world.machine_a, sandbox_id="sbx-1", actor=7)


async def test_real_duplicate_key_error_is_an_expected_conflict(world) -> None:
    """Real duplicate key error is an expected conflict."""
    pol = _tbl("ai_sandbox_policies")
    now = sa.func.now()
    with world.db.engine.begin() as conn:
        conn.execute(
            pol.insert().values(
                scope_type="org",
                scope_key=f"org:{world.org_a}",
                organization_id=world.org_a,
                team_id=None,
                document=GOOD_DOC,
                revision=1,
                updated_by=ADMIN_USER_ID,
                created_at=now,
                updated_at=now,
            )
        )
    with pytest.raises(sa.exc.IntegrityError) as info:
        with world.db.engine.begin() as conn:
            conn.execute(
                pol.insert().values(
                    scope_type="org",
                    scope_key=f"org:{world.org_a}",
                    organization_id=world.org_a,
                    team_id=None,
                    document=GOOD_DOC,
                    revision=1,
                    updated_by=ADMIN_USER_ID,
                    created_at=now,
                    updated_at=now,
                )
            )
    assert is_expected_conflict(info.value)


async def test_other_database_errors_are_not_expected_conflicts(world) -> None:
    """Other database errors are not expected conflicts."""
    with pytest.raises(sa.exc.OperationalError) as info:
        with world.db.engine.connect() as conn:
            conn.execute(sa.text("SELECT * FROM no_such_table_for_test"))
    assert not is_expected_conflict(info.value)
