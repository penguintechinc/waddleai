"""Branch coverage for the AI sandbox MCP admin tools and adapter, on the real schema.

Each test names a rule the tools or adapter enforce. Breaking that rule makes the test fail.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from services.management.app.models_sqlalchemy import Base
from shared.mcp.ai_sandbox_errors import (
    AiSandboxConflictError,
    AiSandboxNotFoundError,
    AiSandboxStoredPolicyError,
    is_expected_conflict,
)
from tests.unit.mcp.ai_sandbox_world import GOOD_DOC, World, insert_raw_policy, seed_world
from tests.unit.mcp.test_ai_sandbox_tools import _tools


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    monkeypatch.setenv("WADDLEAI_FLAG_MCP_V2", "1")
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "1")


@pytest.fixture
def world(real_schema_db) -> World:
    """A seeded real-schema world."""
    return seed_world(real_schema_db)


def _tbl(name: str) -> sa.Table:
    return Base.metadata.tables[name]


# --- policy tools: scope and validation -------------------------------------------------


async def test_global_put_with_an_org_id_is_refused(world) -> None:
    """Global put with an org id is refused."""
    with pytest.raises(ValueError, match="org_id must be omitted"):
        await _tools(world).manage_ai_sandbox_policy(
            action="put", scope_type="global", org_id=world.org_a, document=GOOD_DOC
        )


async def test_global_put_with_a_team_id_is_refused(world) -> None:
    """Global put with a team id is refused."""
    with pytest.raises(ValueError, match="team_id must be omitted"):
        await _tools(world).manage_ai_sandbox_policy(
            action="put", scope_type="global", team_id=world.team_a1, document=GOOD_DOC
        )


async def test_org_scope_needs_org_and_refuses_team(world) -> None:
    """Org scope needs org and refuses team."""
    tools = _tools(world)
    with pytest.raises(ValueError, match="org_id is required"):
        await tools.manage_ai_sandbox_policy(action="put", scope_type="org", document=GOOD_DOC)
    with pytest.raises(ValueError, match="team_id must be omitted"):
        await tools.manage_ai_sandbox_policy(
            action="put",
            scope_type="org",
            org_id=world.org_a,
            team_id=world.team_a1,
            document=GOOD_DOC,
        )


async def test_team_scope_needs_org_and_team(world) -> None:
    """Team scope needs org and team."""
    tools = _tools(world)
    with pytest.raises(ValueError, match="org_id is required"):
        await tools.manage_ai_sandbox_policy(
            action="put", scope_type="team", team_id=world.team_a1, document=GOOD_DOC
        )
    with pytest.raises(ValueError, match="team_id is required"):
        await tools.manage_ai_sandbox_policy(
            action="put", scope_type="team", org_id=world.org_a, document=GOOD_DOC
        )


async def test_team_must_belong_to_the_org(world) -> None:
    """Team must belong to the org."""
    with pytest.raises(AiSandboxNotFoundError):
        await _tools(world).manage_ai_sandbox_policy(
            action="put",
            scope_type="team",
            org_id=world.org_a,
            team_id=world.team_b1,
            document=GOOD_DOC,
        )


async def test_team_scope_put_and_effective_read(world) -> None:
    """Team scope put and effective read."""
    tools = _tools(world)
    out = await tools.manage_ai_sandbox_policy(
        action="put",
        scope_type="team",
        org_id=world.org_a,
        team_id=world.team_a1,
        document=GOOD_DOC,
    )
    assert out["policy"]["scope_key"] == f"team:{world.team_a1}"
    eff = await tools.get_ai_sandbox_effective_policy(org_id=world.org_a, team_id=world.team_a1)
    assert eff["etag"]


async def test_effective_policy_rejects_a_team_outside_the_org(world) -> None:
    """Effective policy rejects a team outside the org."""
    with pytest.raises(AiSandboxNotFoundError):
        await _tools(world).get_ai_sandbox_effective_policy(
            org_id=world.org_a, team_id=world.team_b1
        )


async def test_effective_policy_for_unknown_org_is_not_found(world) -> None:
    """Effective policy for unknown org is not found."""
    with pytest.raises(AiSandboxNotFoundError):
        await _tools(world).get_ai_sandbox_effective_policy(org_id=9999)


async def test_put_requires_a_document_and_bad_action_is_refused(world) -> None:
    """Put requires a document and bad action is refused."""
    tools = _tools(world)
    with pytest.raises(ValueError, match="document is required"):
        await tools.manage_ai_sandbox_policy(action="put", scope_type="global")
    with pytest.raises(ValueError, match="action"):
        await tools.manage_ai_sandbox_policy(action="rename", scope_type="global")


async def test_delete_missing_policy_is_not_found(world) -> None:
    """Delete missing policy is not found."""
    with pytest.raises(AiSandboxNotFoundError):
        await _tools(world).manage_ai_sandbox_policy(
            action="delete", scope_type="org", org_id=world.org_b, expected_revision=1
        )


async def test_delete_with_stale_revision_is_a_conflict(world) -> None:
    """Delete with stale revision is a conflict."""
    tools = _tools(world)
    await tools.manage_ai_sandbox_policy(
        action="put", scope_type="org", org_id=world.org_a, document=GOOD_DOC
    )
    with pytest.raises(AiSandboxConflictError):
        await tools.manage_ai_sandbox_policy(
            action="delete", scope_type="org", org_id=world.org_a, expected_revision=7
        )


async def test_update_with_matching_revision_increments(world) -> None:
    """Update with matching revision increments."""
    tools = _tools(world)
    await tools.manage_ai_sandbox_policy(
        action="put", scope_type="org", org_id=world.org_a, document=GOOD_DOC
    )
    out = await tools.manage_ai_sandbox_policy(
        action="put",
        scope_type="org",
        org_id=world.org_a,
        document=GOOD_DOC,
        expected_revision=1,
    )
    assert out["action"] == "updated"
    assert out["policy"]["revision"] == 2


async def test_put_with_stale_revision_on_update_is_a_conflict(world) -> None:
    """Put with stale revision on update is a conflict."""
    tools = _tools(world)
    await tools.manage_ai_sandbox_policy(
        action="put", scope_type="org", org_id=world.org_a, document=GOOD_DOC
    )
    with pytest.raises(AiSandboxConflictError):
        await tools.manage_ai_sandbox_policy(
            action="put",
            scope_type="org",
            org_id=world.org_a,
            document=GOOD_DOC,
            expected_revision=4,
        )


async def test_put_with_expected_revision_on_a_new_scope_is_a_conflict(world) -> None:
    """Put with expected revision on a new scope is a conflict."""
    with pytest.raises(AiSandboxConflictError):
        await _tools(world).manage_ai_sandbox_policy(
            action="put",
            scope_type="org",
            org_id=world.org_a,
            document=GOOD_DOC,
            expected_revision=3,
        )


async def test_negative_expected_revision_is_refused(world) -> None:
    """Negative expected revision is refused."""
    with pytest.raises(ValueError, match="expected_revision"):
        await _tools(world).manage_ai_sandbox_policy(
            action="put", scope_type="global", document=GOOD_DOC, expected_revision=-1
        )


async def test_effective_policy_merges_global_org_and_team(world) -> None:
    """Effective policy merges global org and team."""
    tools = _tools(world)
    team_doc = {"version": 1, "resources": {"cpus": 2}}
    await tools.manage_ai_sandbox_policy(action="put", scope_type="global", document=GOOD_DOC)
    await tools.manage_ai_sandbox_policy(
        action="put", scope_type="org", org_id=world.org_a, document=GOOD_DOC
    )
    await tools.manage_ai_sandbox_policy(
        action="put",
        scope_type="team",
        org_id=world.org_a,
        team_id=world.team_a1,
        document=team_doc,
    )
    eff = await tools.get_ai_sandbox_effective_policy(org_id=world.org_a, team_id=world.team_a1)
    assert eff["document"]["resources"]["cpus"] == 2
    assert "unset_fields" in eff


async def test_stored_team_layer_that_does_not_parse_is_an_error(world) -> None:
    """Stored team layer that does not parse is an error."""
    insert_raw_policy(world.db, f"team:{world.team_a1}", {"version": 42}, world.org_a)
    with pytest.raises(AiSandboxStoredPolicyError) as info:
        await _tools(world).get_ai_sandbox_effective_policy(
            org_id=world.org_a, team_id=world.team_a1
        )
    assert "team:" in str(info.value)


async def test_list_policies_filters_by_org_and_includes_global(world) -> None:
    """List policies filters by org and includes global."""
    tools = _tools(world)
    await tools.manage_ai_sandbox_policy(action="put", scope_type="global", document=GOOD_DOC)
    await tools.manage_ai_sandbox_policy(
        action="put", scope_type="org", org_id=world.org_b, document=GOOD_DOC
    )
    scoped = await tools.list_ai_sandbox_policies(org_id=world.org_a)
    keys = {item["scope_key"] for item in scoped["items"]}
    assert keys == {"global"}
    everything = await tools.list_ai_sandbox_policies()
    assert {"global", f"org:{world.org_b}"} <= {i["scope_key"] for i in everything["items"]}


# --- machines ---------------------------------------------------------------------------


async def test_machine_status_is_active_stale_or_revoked(world) -> None:
    """Machine status is active stale or revoked."""
    tools = _tools(world)
    # machine_b was never seen, so it reads as stale; machine_a is fresh.
    rows = await tools.list_ai_sandbox_machines()
    statuses = {item["machine_id"]: item["status"] for item in rows["items"]}
    assert statuses[world.machine_a] == "active"
    assert statuses[world.machine_b] == "stale"
    await tools.revoke_ai_sandbox_machine(machine_id=world.machine_b)
    rows = await tools.list_ai_sandbox_machines()
    statuses = {item["machine_id"]: item["status"] for item in rows["items"]}
    assert statuses[world.machine_b] == "revoked"


async def test_machine_list_filters_by_status_and_team(world) -> None:
    """Machine list filters by status and team."""
    tools = _tools(world)
    active = await tools.list_ai_sandbox_machines(status="active")
    assert [i["machine_id"] for i in active["items"]] == [world.machine_a]
    in_team = await tools.list_ai_sandbox_machines(team_id=world.team_a1)
    assert [i["machine_id"] for i in in_team["items"]] == [world.machine_a]


async def test_unknown_machine_status_filter_is_refused(world) -> None:
    """Unknown machine status filter is refused."""
    with pytest.raises(ValueError):
        await _tools(world).list_ai_sandbox_machines(status="bogus")


async def test_revoke_returns_public_id_only(world) -> None:
    """Revoke returns public id only."""
    out = await _tools(world).revoke_ai_sandbox_machine(machine_id=world.machine_b)
    assert out["machine_id"] == world.machine_b
    assert "id" not in out


# --- sandboxes --------------------------------------------------------------------------


async def test_list_sandboxes_filters(world) -> None:
    """List sandboxes filters."""
    tools = _tools(world)
    by_machine = await tools.list_ai_sandboxes(machine_id=world.machine_a, state="running")
    assert by_machine["total"] == 1
    by_org = await tools.list_ai_sandboxes(org_id=world.org_a)
    assert by_org["total"] == 1
    none = await tools.list_ai_sandboxes(org_id=world.org_b)
    assert none["total"] == 0


async def test_stop_on_an_instance_that_is_not_running_is_a_conflict(world) -> None:
    """Stop on an instance that is not running is a conflict."""
    inst = _tbl("ai_sandbox_instances")
    with world.db.engine.begin() as conn:
        conn.execute(inst.update().values(state="exited"))
    with pytest.raises(AiSandboxConflictError):
        await _tools(world).stop_ai_sandbox(machine_id=world.machine_a, sandbox_id="sbx-1")


async def test_stop_is_refused_for_an_unknown_machine_id_format(world) -> None:
    """Stop is refused for an unknown machine id format."""
    with pytest.raises(ValueError, match="machine_id"):
        await _tools(world).stop_ai_sandbox(machine_id="7", sandbox_id="sbx-1")


async def test_list_sandboxes_refuses_bad_state_and_machine(world) -> None:
    """List sandboxes refuses bad state and machine."""
    tools = _tools(world)
    with pytest.raises(ValueError):
        await tools.list_ai_sandboxes(state="bogus")
    with pytest.raises(ValueError):
        await tools.list_ai_sandboxes(machine_id="not-a-uuid")


# --- audit ------------------------------------------------------------------------------


async def _audit_row(world, **overrides) -> None:
    audit = _tbl("ai_sandbox_audit_events")
    now = datetime.now(UTC).replace(tzinfo=None)
    machines = _tbl("ai_sandbox_machines")
    with world.db.engine.connect() as conn:
        machine_pk = conn.execute(
            sa.select(machines.c.id).where(machines.c.public_id == world.machine_a)
        ).scalar_one()
    values = {
        "machine_id": machine_pk,
        "organization_id": world.org_a,
        "event_id": str(uuid.uuid4()),
        "sandbox_id": "sbx-1",
        "occurred_at": now,
        "allowed": True,
        "host": "api.example.com",
        "port": 443,
        "binary_path": "/usr/bin/curl",
        "matched_rule": "ok",
    }
    values.update(overrides)
    with world.db.engine.begin() as conn:
        conn.execute(audit.insert().values(**values))


async def test_audit_filters_and_time_window(world) -> None:
    """Audit filters and time window."""
    tools = _tools(world)
    now = datetime.now(UTC).replace(tzinfo=None)
    await _audit_row(world, allowed=True, occurred_at=now)
    await _audit_row(world, allowed=False, occurred_at=now - timedelta(days=2))
    denied = await tools.search_ai_sandbox_audit(allowed=False)
    assert denied["total"] == 1
    sandbox = await tools.search_ai_sandbox_audit(sandbox_id="sbx-1", org_id=world.org_a)
    assert sandbox["total"] == 2
    since = (now - timedelta(days=1)).replace(tzinfo=UTC).isoformat()
    recent = await tools.search_ai_sandbox_audit(since=since)
    assert recent["total"] == 1
    until = now.replace(tzinfo=UTC).isoformat()
    older = await tools.search_ai_sandbox_audit(until=until)
    assert older["total"] >= 1


async def test_audit_refuses_a_bad_sandbox_id(world) -> None:
    """Audit refuses a bad sandbox id."""
    with pytest.raises(ValueError):
        await _tools(world).search_ai_sandbox_audit(sandbox_id="../x")


async def test_audit_refuses_an_until_before_since(world) -> None:
    """Audit refuses an until before since."""
    with pytest.raises(ValueError):
        await _tools(world).search_ai_sandbox_audit(
            since="2026-01-02T00:00:00+00:00", until="2026-01-01T00:00:00+00:00"
        )


async def test_audit_offset_and_limit_validation(world) -> None:
    """Audit offset and limit validation."""
    tools = _tools(world)
    with pytest.raises(ValueError):
        await tools.search_ai_sandbox_audit(offset=-1)
    with pytest.raises(ValueError):
        await tools.search_ai_sandbox_audit(limit=0)
    big = await tools.search_ai_sandbox_audit(limit=500)
    assert big["limit"] == 200


async def test_audit_time_must_be_offset_aware(world) -> None:
    """Audit time must be offset aware."""
    with pytest.raises(ValueError, match="since"):
        await _tools(world).search_ai_sandbox_audit(since="2026-01-01T00:00:00")
    with pytest.raises(ValueError, match="until"):
        await _tools(world).search_ai_sandbox_audit(until=12345)  # type: ignore[arg-type]


# --- adapter direct calls for branches the tools do not reach ---------------------------


def test_expected_conflict_recognises_mysql_and_postgres_codes() -> None:
    """Expected conflict recognises mysql and postgres codes."""

    class DriverOrigError(Exception):
        def __init__(self, *args, sqlstate=None):
            super().__init__(*args)
            self.sqlstate = sqlstate

    class WrappedError(Exception):
        def __init__(self, orig):
            super().__init__(str(orig))
            self.orig = orig

    assert is_expected_conflict(WrappedError(DriverOrigError(1062, "dup")))
    assert is_expected_conflict(WrappedError(DriverOrigError("x", sqlstate="23505")))
    assert not is_expected_conflict(WrappedError(DriverOrigError("x", sqlstate="42P01")))
    assert not is_expected_conflict(Exception("no orig at all"))
    assert not is_expected_conflict(WrappedError(DriverOrigError("disk I/O error")))
