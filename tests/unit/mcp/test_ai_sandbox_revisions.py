"""MCP policy writes name the revision they change, as the HTTP routes require.

A put with no positive ``expected_revision`` creates only; on an existing scope it conflicts.
A delete must name a positive revision. Real SQLite schema, no mocks.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from shared.mcp.ai_sandbox_adapter import DbAiSandboxAdminService
from shared.mcp.ai_sandbox_errors import AiSandboxConflictError
from shared.mcp.ai_sandbox_tables import ai_sandbox_policies
from shared.mcp.ai_sandbox_tools import AiSandboxAdminMixin
from tests.unit.mcp.ai_sandbox_world import ADMIN_USER_ID, GOOD_DOC, World, seed_world


@pytest.fixture
def world(real_schema_db) -> World:
    """A seeded real-schema world."""
    return seed_world(real_schema_db)


@pytest.fixture
def service(world) -> DbAiSandboxAdminService:
    """The DB-backed admin service over the seeded world."""
    return DbAiSandboxAdminService(world.db)


async def _put(service, org_id: int, expected: int | None):
    return await service.manage_policy(
        action="put",
        scope_type="org",
        org_id=org_id,
        team_id=None,
        document=GOOD_DOC,
        expected_revision=expected,
        actor=ADMIN_USER_ID,
    )


async def _delete(service, org_id: int, expected: int | None):
    return await service.manage_policy(
        action="delete",
        scope_type="org",
        org_id=org_id,
        team_id=None,
        document=None,
        expected_revision=expected,
        actor=ADMIN_USER_ID,
    )


async def test_put_without_revision_on_existing_scope_conflicts(service, world) -> None:
    """A put with no expected revision cannot overwrite an existing policy."""
    await _put(service, world.org_a, None)
    with pytest.raises(AiSandboxConflictError):
        await _put(service, world.org_a, None)


async def test_put_with_zero_revision_on_existing_scope_conflicts(service, world) -> None:
    """Zero is create-only, so it conflicts on an existing scope and writes nothing."""
    await _put(service, world.org_a, None)
    with pytest.raises(AiSandboxConflictError):
        await _put(service, world.org_a, 0)
    assert (await _put_current(service, world.org_a)) == 1


async def test_put_with_positive_revision_updates_only_that_revision(service, world) -> None:
    """A positive revision replaces exactly that revision; a stale one conflicts."""
    await _put(service, world.org_a, None)
    result = await _put(service, world.org_a, 1)
    assert result["policy"]["revision"] == 2
    with pytest.raises(AiSandboxConflictError):
        await _put(service, world.org_a, 1)


async def test_delete_without_revision_is_refused(service, world) -> None:
    """A delete with no expected revision is refused before anything is removed."""
    await _put(service, world.org_a, None)
    with pytest.raises(ValueError, match="expected_revision"):
        await _delete(service, world.org_a, None)
    assert (await _put_current(service, world.org_a)) == 1


async def test_delete_with_stale_revision_is_a_conflict(service, world) -> None:
    """A stale delete is a conflict and leaves the policy in place."""
    await _put(service, world.org_a, None)
    with pytest.raises(AiSandboxConflictError):
        await _delete(service, world.org_a, 9)
    assert (await _put_current(service, world.org_a)) == 1


async def test_delete_with_current_revision_removes_the_policy(service, world) -> None:
    """A delete naming the current revision removes it."""
    await _put(service, world.org_a, None)
    result = await _delete(service, world.org_a, 1)
    assert result["action"] == "deleted"


async def test_two_concurrent_creates_give_one_success_and_one_conflict(service, world) -> None:
    """Two creates for the same empty scope: exactly one succeeds, one conflicts."""
    outcomes = await asyncio.gather(
        _put(service, world.org_a, None),
        _put(service, world.org_a, None),
        return_exceptions=True,
    )
    successes = [o for o in outcomes if isinstance(o, dict)]
    conflicts = [o for o in outcomes if isinstance(o, AiSandboxConflictError)]
    assert len(successes) == 1
    assert len(conflicts) == 1


async def _put_current(service, org_id: int) -> int:
    """Read the stored revision of an org policy by its scope key."""
    with service._engine.connect() as conn:
        row = conn.execute(
            select(ai_sandbox_policies.c.revision).where(
                ai_sandbox_policies.c.scope_key == f"org:{org_id}"
            )
        ).scalar_one()
    return int(row)


def test_tool_descriptions_state_the_revision_rules() -> None:
    """The advertised descriptions say what a delete and a put require."""
    manage = AiSandboxAdminMixin.manage_ai_sandbox_policy.__doc__ or ""
    assert "expected_revision" in manage
    assert "required for a delete" in manage
    assert "only creates" in manage


def test_machine_list_description_marks_last_error_untrusted() -> None:
    """The machine list description calls last_error untrusted machine text."""
    listing = AiSandboxAdminMixin.list_ai_sandbox_machines.__doc__ or ""
    assert "last_error" in listing
    assert "untrusted" in listing
    assert "policy_current" in listing


async def test_recreated_scope_is_not_removed_by_an_old_revision(service, world) -> None:
    """After a delete and a recreate, a stale delete naming the old revision must conflict."""
    await _put(service, world.org_a, None)
    await _delete(service, world.org_a, 1)
    recreated = await _put(service, world.org_a, None)
    assert recreated["policy"]["revision"] == 3
    with pytest.raises(AiSandboxConflictError):
        await _delete(service, world.org_a, 1)
    assert (await _put_current(service, world.org_a)) == 3
