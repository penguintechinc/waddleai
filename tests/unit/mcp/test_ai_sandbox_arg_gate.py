"""Argument checks for the AI sandbox admin tools run after their feature gates.

Every test goes through a real MCP client session (``call_tool``) on the real SQLite schema.
The checks are: both flags and freshness first, then declared-argument errors as fixed
messages, then the raw string refusal that stops FastMCP from parsing ``"null"`` or a JSON
string into a value. Stop's audit row names the machine and the sandbox together.
"""

from __future__ import annotations

import json
import time
from typing import Any
from unittest.mock import AsyncMock

import mcp.shared.memory as mcp_memory
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError

from shared.mcp.ai_sandbox_adapter import DbAiSandboxAdminService
from shared.mcp.server import build_admin_server
from shared.mcp.tools import AdminTools, ToolContext
from tests.unit.mcp.ai_sandbox_world import GOOD_DOC, World, seed_world

# The advertised contract for the eight tools: (required, {property: json type}).
# The wire guard must not change either part.
EXPECTED_CONTRACT: dict[str, tuple[list[str], dict[str, Any]]] = {
    "list_ai_sandbox_policies": (
        [],
        {"org_id": ["integer", "null"], "limit": "integer", "offset": "integer"},
    ),
    "get_ai_sandbox_effective_policy": (
        ["org_id"],
        {"org_id": "integer", "team_id": ["integer", "null"]},
    ),
    "list_ai_sandbox_machines": (
        [],
        {
            "org_id": ["integer", "null"],
            "team_id": ["integer", "null"],
            "status": ["string", "null"],
            "limit": "integer",
            "offset": "integer",
        },
    ),
    "list_ai_sandboxes": (
        [],
        {
            "org_id": ["integer", "null"],
            "machine_id": ["string", "null"],
            "state": ["string", "null"],
            "limit": "integer",
            "offset": "integer",
        },
    ),
    "search_ai_sandbox_audit": (
        [],
        {
            "org_id": ["integer", "null"],
            "machine_id": ["string", "null"],
            "sandbox_id": ["string", "null"],
            "allowed": ["boolean", "null"],
            "since": ["string", "null"],
            "until": ["string", "null"],
            "limit": "integer",
            "offset": "integer",
        },
    ),
    "manage_ai_sandbox_policy": (
        ["action", "scope_type"],
        {
            "action": "string",
            "scope_type": "string",
            "org_id": ["integer", "null"],
            "team_id": ["integer", "null"],
            "document": ["object", "null"],
            "expected_revision": ["integer", "null"],
        },
    ),
    "revoke_ai_sandbox_machine": (["machine_id"], {"machine_id": "string"}),
    "stop_ai_sandbox": (
        ["machine_id", "sandbox_id"],
        {"machine_id": "string", "sandbox_id": "string"},
    ),
}


@pytest.fixture
def world(real_schema_db) -> World:
    """A seeded real-schema world."""
    return seed_world(real_schema_db)


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    """Both flags on unless a test turns one off."""
    monkeypatch.setenv("WADDLEAI_FLAG_MCP_V2", "1")
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "1")


def _tools(world: World, service: Any = None) -> AdminTools:
    """Admin tools as user 7 on the seeded world."""
    ctx = ToolContext(
        org_id=world.org_a,
        user_uuid="7",
        session_id="sess-1",
        workspace_hint=None,
        scopes=frozenset(),
        authenticated_at=time.time(),
    )
    return AdminTools(
        ctx,
        usage=AsyncMock(),
        config=AsyncMock(),
        ai_sandbox=service if service is not None else DbAiSandboxAdminService(world.db),
    )


async def _call(tools: AdminTools, name: str, args: dict[str, Any]) -> Any:
    """Call one tool through a connected MCP client session."""
    server = build_admin_server(tools)
    async with mcp_memory.create_connected_server_and_client_session(server._mcp_server) as client:
        await client.initialize()
        return await client.call_tool(name, args)


async def _list_tools(tools: AdminTools) -> dict[str, Any]:
    """Advertised tools by name, through a client session."""
    server = build_admin_server(tools)
    async with mcp_memory.create_connected_server_and_client_session(server._mcp_server) as client:
        await client.initialize()
        return {tool.name: tool for tool in (await client.list_tools()).tools}


def _text(result: Any) -> str:
    """All text content of a tool result, joined."""
    return "".join(getattr(part, "text", "") for part in result.content)


def _count(world: World, table: str) -> int:
    """Row count of a real-schema table."""
    t = sa.Table(table, sa.MetaData(), autoload_with=world.db.engine)
    with world.db.engine.connect() as conn:
        return int(conn.execute(sa.select(sa.func.count()).select_from(t)).scalar_one())


def _assert_fixed(result: Any, *, must_have: str) -> str:
    """An error result with the expected fixed text and no pydantic or call echo."""
    text = _text(result)
    assert result.isError
    assert must_have in text
    assert "validation error" not in text.lower()
    assert "input_value" not in text
    assert "{" not in text
    return text


async def test_missing_required_argument_is_a_fixed_message(world) -> None:
    """A missing required argument returns a fixed message, not FastMCP's pydantic text."""
    result = await _call(_tools(world), "get_ai_sandbox_effective_policy", {})
    _assert_fixed(result, must_have="org_id is required")


async def test_missing_argument_on_manage_names_only_the_declared_parameter(world) -> None:
    """The message names the declared parameter and no value."""
    result = await _call(_tools(world), "manage_ai_sandbox_policy", {"action": "put"})
    text = _assert_fixed(result, must_have="scope_type is required")
    assert "action" not in text
    assert "put" not in text


async def test_flags_are_checked_before_argument_errors(world, monkeypatch) -> None:
    """With the AI sandbox flag off, a bad call reports the flag, not the argument."""
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "0")
    result = await _call(_tools(world), "get_ai_sandbox_effective_policy", {})
    text = _text(result)
    assert result.isError
    assert "waddleai.ai_sandbox" in text
    assert "is required" not in text


async def test_mcp_v2_is_checked_before_argument_errors(world, monkeypatch) -> None:
    """With mcp_v2 off, a bad write reports the flag, not the argument."""
    monkeypatch.setenv("WADDLEAI_FLAG_MCP_V2", "0")
    result = await _call(_tools(world), "stop_ai_sandbox", {"machine_id": world.machine_a})
    text = _text(result)
    assert result.isError
    assert "waddleai.mcp_v2" in text
    assert "is required" not in text


async def test_unknown_argument_is_reported_without_repeating_it(world) -> None:
    """An unknown name is refused as 'unknown argument'; neither the name nor value appears."""
    result = await _call(
        _tools(world),
        "get_ai_sandbox_effective_policy",
        {"org_id": world.org_a, "orgid_typo": "zzz-secret-value"},
    )
    text = _assert_fixed(result, must_have="unknown argument")
    assert "orgid_typo" not in text
    assert "zzz-secret-value" not in text


async def test_string_for_integer_revision_is_refused_and_nothing_changes(world) -> None:
    """expected_revision "null" is refused before the revision check, so no delete happens."""
    before = _count(world, "ai_sandbox_policy_revisions")
    result = await _call(
        _tools(world),
        "manage_ai_sandbox_policy",
        {"action": "delete", "scope_type": "global", "expected_revision": "null"},
    )
    _assert_fixed(result, must_have="expected_revision must be an integer")
    assert _count(world, "ai_sandbox_policy_revisions") == before


async def test_json_string_document_is_refused_and_nothing_is_written(world) -> None:
    """A JSON string is never parsed into a document."""
    before = _count(world, "ai_sandbox_policy_revisions")
    result = await _call(
        _tools(world),
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": json.dumps(GOOD_DOC)},
    )
    _assert_fixed(result, must_have="document must be an object")
    assert _count(world, "ai_sandbox_policy_revisions") == before


async def test_string_for_integer_limit_is_refused(world) -> None:
    """A numeric string for a limit is refused, not coerced."""
    result = await _call(_tools(world), "list_ai_sandboxes", {"org_id": world.org_a, "limit": "10"})
    _assert_fixed(result, must_have="limit must be an integer")


@pytest.mark.parametrize("name", ["since", "until"])
@pytest.mark.parametrize("value", ["9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"])
async def test_out_of_range_time_names_the_field(world, name, value) -> None:
    """A time that overflows when converted to UTC names its field, like other argument errors."""
    result = await _call(
        _tools(world), "search_ai_sandbox_audit", {"org_id": world.org_a, name: value}
    )
    _assert_fixed(result, must_have=f"{name} must be an offset-aware ISO 8601 time")


async def test_advertised_contract_is_unchanged(world) -> None:
    """Names, required lists and property types of the eight tools match the contract."""
    listed = await _list_tools(_tools(world))
    for name, (required, properties) in EXPECTED_CONTRACT.items():
        schema = listed[name].inputSchema
        assert sorted(schema.get("required", [])) == sorted(required), name
        assert set(schema["properties"]) == set(properties), name
        for prop, expected_type in properties.items():
            assert schema["properties"][prop].get("type") == expected_type, (name, prop)


async def test_stop_audit_names_machine_and_sandbox(world) -> None:
    """Stop's audit resource id is the machine public id and the sandbox id, joined by '/'."""
    await _call(
        _tools(world),
        "stop_ai_sandbox",
        {"machine_id": world.machine_a, "sandbox_id": "sbx-1"},
    )
    audit = sa.Table("audit_log", sa.MetaData(), autoload_with=world.db.engine)
    with world.db.engine.connect() as conn:
        rows = conn.execute(
            sa.select(audit.c.resource_id).where(audit.c.path == "/mcp/admin/stop_ai_sandbox")
        ).all()
    assert [r.resource_id for r in rows] == [f"{world.machine_a}/sbx-1"]


async def test_same_sandbox_id_on_two_machines_gives_distinct_audit_rows(world) -> None:
    """Sandbox ids are unique per machine only, so the audit keeps the machine in the key."""
    instances = sa.Table("ai_sandbox_instances", sa.MetaData(), autoload_with=world.db.engine)
    machines = sa.Table("ai_sandbox_machines", sa.MetaData(), autoload_with=world.db.engine)
    with world.db.engine.begin() as conn:
        machine_b_id = conn.execute(
            sa.select(machines.c.id).where(machines.c.public_id == world.machine_b)
        ).scalar_one()
        conn.execute(
            instances.insert().values(
                machine_id=machine_b_id,
                sandbox_id="sbx-1",
                agent="codex",
                state="running",
                started_at=_now(),
                updated_at=_now(),
            )
        )
    for machine in (world.machine_a, world.machine_b):
        result = await _call(
            _tools(world),
            "stop_ai_sandbox",
            {"machine_id": machine, "sandbox_id": "sbx-1"},
        )
        assert not result.isError, _text(result)
    audit = sa.Table("audit_log", sa.MetaData(), autoload_with=world.db.engine)
    with world.db.engine.connect() as conn:
        ids = [
            r.resource_id
            for r in conn.execute(
                sa.select(audit.c.resource_id).where(audit.c.path == "/mcp/admin/stop_ai_sandbox")
            )
        ]
    assert sorted(ids) == sorted([f"{world.machine_a}/sbx-1", f"{world.machine_b}/sbx-1"])


async def test_delete_audit_failure_keeps_policy_and_writes_no_tombstone(
    world, monkeypatch
) -> None:
    """If the delete's audit insert fails, the policy stays and no tombstone is written."""
    put = await _call(
        _tools(world),
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": GOOD_DOC},
    )
    assert not put.isError, _text(put)
    revisions_before = _count(world, "ai_sandbox_policy_revisions")
    policies_before = _count(world, "ai_sandbox_policies")

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise OperationalError("INSERT INTO audit_log", {}, Exception("audit down"))

    monkeypatch.setattr("shared.mcp.ai_sandbox_writes.write_audit_row", boom)
    result = await _call(
        _tools(world),
        "manage_ai_sandbox_policy",
        {"action": "delete", "scope_type": "global", "expected_revision": 1},
    )
    assert result.isError
    assert _count(world, "ai_sandbox_policies") == policies_before
    assert _count(world, "ai_sandbox_policy_revisions") == revisions_before


def _now():
    """A naive UTC timestamp for the real-schema DateTime columns."""
    from datetime import UTC, datetime

    return datetime.now(UTC).replace(tzinfo=None)
