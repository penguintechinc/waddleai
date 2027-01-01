"""Org and team deletes on /mcp/admin refuse while AI sandbox rows still reference them.

Real SQLite schema, no mocks, except the one test that forces the guard to pass so the real
foreign-key error from the driver is the thing being converted.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy import event

import shared.mcp.adapters as adapters
from shared.mcp.adapters import DbHubAdminService
from tests.unit.mcp.ai_sandbox_world import insert_raw_policy, seed_world

REFUSED = "delete it through the management API or web UI"


@pytest.fixture
def world(real_schema_db):
    """A seeded real-schema world."""
    return seed_world(real_schema_db)


@pytest.fixture
def fk_world(world):
    """The seeded world with foreign-key enforcement on every new connection."""

    @event.listens_for(world.db.engine, "connect")
    def _enable_fk(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    world.db.engine.dispose()
    return world


def _count(engine: sa.Engine, table: str, **where: int) -> int:
    """Rows in ``table`` whose columns equal the given values. Bound parameters only."""
    t = sa.table(table, *[sa.column(name) for name in where])
    stmt = sa.select(sa.func.count()).select_from(t).where(*[t.c[k] == v for k, v in where.items()])
    with engine.connect() as conn:
        return int(conn.execute(stmt).scalar_one())


async def test_org_with_a_machine_or_token_cannot_be_deleted(world) -> None:
    """Org with a machine or token cannot be deleted."""
    svc = DbHubAdminService(world.db)
    with pytest.raises(ValueError, match="organization") as info:
        await svc.manage_organization(action="delete", org_id=world.org_a)
    assert REFUSED in str(info.value)
    assert _count(world.db.engine, "organizations", id=world.org_a) == 1


async def test_org_with_only_a_policy_cannot_be_deleted(world) -> None:
    """Org with only a policy cannot be deleted."""
    insert_raw_policy(world.db, f"org:{world.org_b}", {"version": 1}, world.org_b)
    # Remove the machine and token of org B so only the policy row holds the reference.
    with world.db.engine.begin() as conn:
        conn.execute(
            sa.text("DELETE FROM ai_sandbox_machines WHERE organization_id = :o"),
            {"o": world.org_b},
        )
    with pytest.raises(ValueError, match=REFUSED):
        await DbHubAdminService(world.db).manage_organization(action="delete", org_id=world.org_b)
    assert _count(world.db.engine, "organizations", id=world.org_b) == 1


async def test_team_with_a_machine_cannot_be_deleted(world) -> None:
    """Team with a machine cannot be deleted."""
    svc = DbHubAdminService(world.db)
    with pytest.raises(ValueError, match=REFUSED):
        await svc.manage_team(action="delete", team_id=world.team_a1)
    assert _count(world.db.engine, "teams", id=world.team_a1) == 1


async def test_refusal_text_never_contains_driver_or_document_text(world) -> None:
    """Refusal text never contains driver or document text."""
    with pytest.raises(ValueError) as info:
        await DbHubAdminService(world.db).manage_team(action="delete", team_id=world.team_a1)
    text = str(info.value)
    assert "sqlite" not in text.lower()
    assert "constraint" not in text.lower()
    assert "{" not in text


async def test_clean_team_and_org_still_delete(world) -> None:
    """Clean team and org still delete."""
    svc = DbHubAdminService(world.db)
    spare_org = int(world.db.organizations.insert(name="gamma", enabled=True))
    spare_team = int(world.db.teams.insert(organization_id=spare_org, name="g1", enabled=True))
    team_out = await svc.manage_team(action="delete", team_id=spare_team)
    org_out = await svc.manage_organization(action="delete", org_id=spare_org)
    assert team_out["status"] == "deleted"
    assert org_out["status"] == "delete"
    assert _count(world.db.engine, "teams", id=spare_team) == 0
    assert _count(world.db.engine, "organizations", id=spare_org) == 0


async def test_real_foreign_key_error_becomes_plain_refusal(fk_world, monkeypatch) -> None:
    """Force the guard to pass so the driver's own RESTRICT foreign key does the refusing."""
    monkeypatch.setattr(adapters, "ai_sandbox_refs_exist", lambda *a, **k: False)
    with pytest.raises(ValueError) as info:
        await DbHubAdminService(fk_world.db).manage_team(action="delete", team_id=fk_world.team_a1)
    assert "still referenced by other records; nothing was deleted" in str(info.value)
    assert REFUSED not in str(info.value)
    assert "FOREIGN KEY" not in str(info.value)
    assert info.value.__cause__ is None
    assert _count(fk_world.db.engine, "teams", id=fk_world.team_a1) == 1


async def test_guard_passes_when_ai_sandbox_tables_are_absent(tmp_path) -> None:
    """An install that never migrated the ai_sandbox tables must still delete freely."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'plain.db'}")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE organizations (id INTEGER PRIMARY KEY, name TEXT, enabled BOOLEAN)"
            )
        )
        conn.execute(
            sa.text(
                "CREATE TABLE teams (id INTEGER PRIMARY KEY, organization_id INTEGER, "
                "name TEXT, enabled BOOLEAN)"
            )
        )
        conn.execute(sa.text("INSERT INTO organizations (id, name, enabled) VALUES (1, 'solo', 1)"))
        conn.execute(
            sa.text("INSERT INTO teams (id, organization_id, name, enabled) VALUES (1, 1, 't', 1)")
        )

    svc = DbHubAdminService(SimpleNamespace(engine=engine))
    assert (await svc.manage_team(action="delete", team_id=1))["status"] == "deleted"
    assert (await svc.manage_organization(action="delete", org_id=1))["status"] == "delete"
