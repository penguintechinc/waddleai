"""Wire types, echo, driver errors, audit rows and rollback for the AI sandbox admin tools.

Every wire-level check goes through a real MCP client session (``call_tool``) on the real
SQLite schema. Nothing here calls the adapter directly except where a test must make a
driver fail.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import mcp.shared.memory as mcp_memory
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, OperationalError

from shared.ai_sandbox import PolicyError
from shared.ai_sandbox.layers import unset_fields
from shared.mcp.ai_sandbox_adapter import DbAiSandboxAdminService
from shared.mcp.server import build_admin_server
from shared.mcp.tools import AdminTools, ToolContext, ToolDisabledError
from tests.unit.mcp.ai_sandbox_world import GOOD_DOC, World, seed_world

RUNNING_MACHINE_SECRET = "SECRET-DRIVER-TEXT"  # noqa: S105 - a fake secret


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


def _table(world: World, name: str) -> sa.Table:
    """Reflect a table from the real schema."""
    return sa.Table(name, sa.MetaData(), autoload_with=world.db.engine)


async def _call(tools: AdminTools, name: str, args: dict[str, Any]) -> Any:
    """Call one tool through a connected MCP client session."""
    server = build_admin_server(tools)
    async with mcp_memory.create_connected_server_and_client_session(server._mcp_server) as client:
        await client.initialize()
        return await client.call_tool(name, args)


def _text(result: Any) -> str:
    """All text content of a tool result, joined."""
    return "".join(getattr(part, "text", "") for part in result.content)


def _policy_rows(world: World) -> list[Any]:
    """Every row in ai_sandbox_policies."""
    with world.db.engine.connect() as conn:
        return list(conn.execute(sa.text("SELECT * FROM ai_sandbox_policies")).mappings())


def _audit_rows(world: World) -> list[Any]:
    """Every row in audit_log, oldest first."""
    table = _table(world, "audit_log")
    with world.db.engine.connect() as conn:
        return list(conn.execute(sa.select(table).order_by(table.c.id)).mappings())


def _force_insert_abort(world: World, table: str) -> None:
    """Make every INSERT on ``table`` fail with a real SQLite RAISE(ABORT)."""
    with world.db.engine.begin() as conn:
        conn.exec_driver_sql(
            f"CREATE TRIGGER force_abort_{table} BEFORE INSERT ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'forced abort'); END"
        )


# --- I1: wire types are strict and the advertised schema is right ----------


async def test_advertised_schema_keeps_integer_and_boolean_types(world) -> None:
    """Relaxing the wire types must not change what clients are told to send."""
    async with mcp_memory.create_connected_server_and_client_session(
        build_admin_server(_tools(world))._mcp_server
    ) as client:
        await client.initialize()
        listed = {t.name: t.inputSchema for t in (await client.list_tools()).tools}
    org_schema = listed["get_ai_sandbox_effective_policy"]["properties"]["org_id"]
    assert org_schema.get("type") == "integer"
    allowed_schema = listed["search_ai_sandbox_audit"]["properties"]["allowed"]
    assert "boolean" in json.dumps(allowed_schema)
    limit_schema = listed["list_ai_sandbox_policies"]["properties"]["limit"]
    assert "integer" in json.dumps(limit_schema)


@pytest.mark.parametrize("bad_org", [True, "1", 1.0])
async def test_wire_coerced_org_id_is_refused_and_writes_nothing(world, bad_org) -> None:
    """A string, float or boolean org_id is refused on the wire and org 1 is never written."""
    tools = _tools(world)
    result = await _call(
        tools,
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "org", "org_id": bad_org, "document": GOOD_DOC},
    )
    assert result.isError
    assert _policy_rows(world) == []


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("list_ai_sandbox_policies", {"limit": True}),
        ("list_ai_sandbox_policies", {"limit": "5"}),
        ("list_ai_sandbox_policies", {"offset": "0"}),
        ("list_ai_sandbox_machines", {"offset": False}),
        ("search_ai_sandbox_audit", {"allowed": "true"}),
        ("search_ai_sandbox_audit", {"allowed": 1}),
        (
            "manage_ai_sandbox_policy",
            {"action": "delete", "scope_type": "global", "expected_revision": True},
        ),
        (
            "manage_ai_sandbox_policy",
            {"action": "delete", "scope_type": "global", "expected_revision": "0"},
        ),
    ],
)
async def test_wire_coerced_scalars_are_refused(world, tool, args) -> None:
    """Booleans and strings are not accepted where integers or booleans are required."""
    result = await _call(_tools(world), tool, args)
    assert result.isError


# --- I2: nothing the caller sent is echoed, and the flag gate comes first ----


async def test_wrong_type_document_is_refused_without_echo(world) -> None:
    """A string document is refused with the fixed message and its value is not echoed."""
    result = await _call(
        _tools(world),
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": "SECRETDOC-123"},
    )
    text = _text(result)
    assert result.isError
    assert "document must be an object" in text
    assert "SECRETDOC" not in text


async def test_bad_action_value_is_not_echoed(world) -> None:
    """A wrong-typed action is refused without echoing the value."""
    result = await _call(
        _tools(world),
        "manage_ai_sandbox_policy",
        {"action": 4242, "scope_type": "global"},
    )
    assert result.isError
    assert "4242" not in _text(result)


async def test_flag_gate_runs_before_document_validation(world, monkeypatch) -> None:
    """With the flag off, a bad document reports the disabled flag and echoes nothing."""
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "0")
    result = await _call(
        _tools(world),
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": "SECRETDOC-999"},
    )
    text = _text(result)
    assert result.isError
    assert "waddleai.ai_sandbox" in text
    assert "SECRETDOC" not in text


# --- I3: driver text never reaches the client, ids stay within int32 ----------


def _driver_error() -> OperationalError:
    """An operational failure whose driver text must never reach a client."""
    return OperationalError(
        f"SELECT * FROM ai_sandbox_policies {RUNNING_MACHINE_SECRET}",  # noqa: S608
        {},
        Exception("x"),
    )


async def test_read_driver_error_is_a_fixed_message(world, monkeypatch) -> None:
    """A driver failure in a read tool returns a fixed message, not the SQL or driver text."""

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise _driver_error()

    monkeypatch.setattr(DbAiSandboxAdminService, "_list_policies", boom)
    result = await _call(_tools(world), "list_ai_sandbox_policies", {})
    text = _text(result)
    assert result.isError
    assert RUNNING_MACHINE_SECRET not in text
    assert "SELECT" not in text


async def test_revoke_and_stop_driver_errors_are_fixed_messages(world, monkeypatch) -> None:
    """Revoke and stop hide driver text too."""

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise _driver_error()

    monkeypatch.setattr(DbAiSandboxAdminService, "_revoke_machine", boom)
    monkeypatch.setattr(DbAiSandboxAdminService, "_stop_sandbox", boom)
    tools = _tools(world)
    revoke = await _call(tools, "revoke_ai_sandbox_machine", {"machine_id": world.machine_a})
    stop = await _call(
        tools,
        "stop_ai_sandbox",
        {"machine_id": world.machine_a, "sandbox_id": "sbx-1"},
    )
    for result in (revoke, stop):
        assert result.isError
        assert RUNNING_MACHINE_SECRET not in _text(result)


async def test_org_check_driver_error_is_a_fixed_message(world, monkeypatch) -> None:
    """A driver failure during the org tenancy check hides driver text."""

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise _driver_error()

    monkeypatch.setattr("shared.mcp.ai_sandbox_reads.require_org", boom)
    result = await _call(_tools(world), "get_ai_sandbox_effective_policy", {"org_id": world.org_a})
    assert result.isError
    assert RUNNING_MACHINE_SECRET not in _text(result)


async def test_write_driver_error_is_a_fixed_message(world, monkeypatch) -> None:
    """An unexpected integrity failure on a policy write hides the driver text."""

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise IntegrityError("INSERT ...", {}, Exception(RUNNING_MACHINE_SECRET))

    monkeypatch.setattr(DbAiSandboxAdminService, "_put", boom)
    result = await _call(
        _tools(world),
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": GOOD_DOC},
    )
    assert result.isError
    assert RUNNING_MACHINE_SECRET not in _text(result)


@pytest.mark.parametrize("field", ["org_id", "team_id"])
async def test_ids_above_int32_are_refused(world, field) -> None:
    """An id above 2**31 - 1 is refused before any query runs."""
    args = {"org_id": world.org_a, field: 2**31}
    result = await _call(_tools(world), "get_ai_sandbox_effective_policy", args)
    assert result.isError
    assert "2147483648" not in _text(result)


async def test_offset_and_revision_above_int32_are_refused(world) -> None:
    """Offsets and revisions are bounded too."""
    tools = _tools(world)
    offset = await _call(tools, "list_ai_sandbox_policies", {"offset": 2**31})
    revision = await _call(
        tools,
        "manage_ai_sandbox_policy",
        {"action": "delete", "scope_type": "global", "expected_revision": 2**31},
    )
    assert offset.isError
    assert revision.isError


# --- I5: each surviving mutation is caught ----------------------------------


async def test_put_rolls_back_policy_when_revision_insert_fails(world) -> None:
    """Revision insert fails for real on SQLite; the new policy must not be committed."""
    _force_insert_abort(world, "ai_sandbox_policy_revisions")
    result = await _call(
        _tools(world),
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": GOOD_DOC},
    )
    assert result.isError
    assert _policy_rows(world) == []


async def test_put_update_rolls_back_when_revision_insert_fails(world) -> None:
    """On update, the stored document and revision stay as they were."""
    tools = _tools(world)
    first = await _call(
        tools,
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": GOOD_DOC},
    )
    assert not first.isError
    before = _policy_rows(world)
    _force_insert_abort(world, "ai_sandbox_policy_revisions")
    changed = {**GOOD_DOC, "resources": {"cpus": 8}}
    result = await _call(
        tools,
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": changed, "expected_revision": 1},
    )
    assert result.isError
    assert _policy_rows(world) == before


async def test_delete_rolls_back_when_tombstone_insert_fails(world) -> None:
    """The tombstone insert fails for real; the policy must still exist at its revision."""
    tools = _tools(world)
    await _call(
        tools,
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": GOOD_DOC},
    )
    before = _policy_rows(world)
    _force_insert_abort(world, "ai_sandbox_policy_revisions")
    result = await _call(
        tools,
        "manage_ai_sandbox_policy",
        {"action": "delete", "scope_type": "global", "expected_revision": 1},
    )
    assert result.isError
    assert _policy_rows(world) == before


async def test_mcp_v2_gate_is_required(world, monkeypatch) -> None:
    """With waddleai.mcp_v2 off, every AI sandbox tool refuses, even with ai_sandbox on."""
    monkeypatch.setenv("WADDLEAI_FLAG_MCP_V2", "0")
    tools = _tools(world, service=AsyncMock())
    with pytest.raises(ToolDisabledError, match="waddleai.mcp_v2"):
        await tools.list_ai_sandbox_policies()
    with pytest.raises(ToolDisabledError, match="waddleai.mcp_v2"):
        await tools.stop_ai_sandbox(machine_id=world.machine_a, sandbox_id="sbx-1")


async def test_ai_sandbox_flag_defaults_to_off(world, monkeypatch) -> None:
    """With no environment override the AI sandbox flag is off."""
    monkeypatch.delenv("WADDLEAI_FLAG_AI_SANDBOX", raising=False)
    tools = _tools(world, service=AsyncMock())
    with pytest.raises(ToolDisabledError, match="waddleai.ai_sandbox"):
        await tools.list_ai_sandbox_policies()


async def test_audit_search_is_scoped_to_the_callers_org(world) -> None:
    """Audit events from another org never appear, even though both orgs hold data."""
    events = _table(world, "ai_sandbox_audit_events")
    machines = _table(world, "ai_sandbox_machines")
    with world.db.engine.begin() as conn:
        ids = {
            row.public_id: int(row.id)
            for row in conn.execute(sa.select(machines.c.id, machines.c.public_id))
        }
        for machine, org in ((world.machine_a, world.org_a), (world.machine_b, world.org_b)):
            conn.execute(
                events.insert().values(
                    machine_id=ids[machine],
                    organization_id=org,
                    event_id=f"evt-{org}",
                    occurred_at=datetime.now(),
                    sandbox_id="sbx-x",
                    host=f"host-{org}.example",
                    port=443,
                    binary_path="/usr/bin/curl",
                    allowed=True,
                    matched_rule="rule",
                    reason="reason",
                    received_at=datetime.now(),
                )
            )
    service = DbAiSandboxAdminService(world.db)
    mine = await service.search_audit(
        org_id=world.org_a,
        machine_id=None,
        sandbox_id=None,
        allowed=None,
        since=None,
        until=None,
        limit=50,
        offset=0,
    )
    hosts = {item["host"] for item in mine["items"]}
    assert hosts == {f"host-{world.org_a}.example"}
    assert mine["total"] == 1


async def test_effective_unset_fields_match_the_http_layers(world) -> None:
    """A team-only field stays unset for the org view; the team layer never counts."""
    team_doc = {**GOOD_DOC, "resources": {"cpus": 2, "mem_mib": 512}}
    global_doc = {"version": 1}
    org_doc = {"version": 1, "credentials": ["github-token"]}
    from tests.unit.mcp.ai_sandbox_world import insert_raw_policy

    insert_raw_policy(world.db, "global", global_doc, None)
    insert_raw_policy(world.db, f"org:{world.org_a}", org_doc, world.org_a)
    insert_raw_policy(world.db, f"team:{world.team_a1}", team_doc, world.org_a)
    from shared.ai_sandbox import parse_policy

    expected = unset_fields([parse_policy(global_doc), parse_policy(org_doc)])
    result = await _call(
        _tools(world),
        "get_ai_sandbox_effective_policy",
        {"org_id": world.org_a, "team_id": world.team_a1},
    )
    assert not result.isError
    payload = json.loads(_text(result))
    assert payload["unset_fields"] == expected
    assert "resources.mem_mib" in payload["unset_fields"]


# --- I6: audit rows in the same transaction ------------------------------------


async def test_put_writes_one_audit_row_with_201_then_200(world) -> None:
    """Create answers 201 and update 200, each with an audit row in the same transaction."""
    tools = _tools(world)
    await _call(
        tools,
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "org", "org_id": world.org_a, "document": GOOD_DOC},
    )
    await _call(
        tools,
        "manage_ai_sandbox_policy",
        {
            "action": "put",
            "scope_type": "org",
            "org_id": world.org_a,
            "document": GOOD_DOC,
            "expected_revision": 1,
        },
    )
    rows = _audit_rows(world)
    assert [(r["method"], r["path"], r["status_code"]) for r in rows] == [
        ("MCP", "/mcp/admin/manage_ai_sandbox_policy", 201),
        ("MCP", "/mcp/admin/manage_ai_sandbox_policy", 200),
    ]
    first = rows[0]
    assert first["user_id"] == 7
    assert first["organization_id"] == world.org_a
    assert first["resource_id"] == f"org:{world.org_a}"
    assert "api.example.com" not in json.dumps([dict(r) for r in rows], default=str)


async def test_delete_writes_an_audit_row(world) -> None:
    """A policy delete answers 200 and writes its audit row."""
    tools = _tools(world)
    await _call(
        tools,
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": GOOD_DOC},
    )
    await _call(
        tools,
        "manage_ai_sandbox_policy",
        {"action": "delete", "scope_type": "global", "expected_revision": 1},
    )
    last = _audit_rows(world)[-1]
    assert last["status_code"] == 200
    assert last["organization_id"] is None
    assert last["resource_id"] == "global"


async def test_revoke_and_repeat_each_write_an_audit_row(world) -> None:
    """Revoke writes a row, and so does an idempotent repeat."""
    tools = _tools(world)
    for _ in range(2):
        result = await _call(tools, "revoke_ai_sandbox_machine", {"machine_id": world.machine_a})
        assert not result.isError
    rows = _audit_rows(world)
    assert len(rows) == 2
    assert all(r["path"] == "/mcp/admin/revoke_ai_sandbox_machine" for r in rows)
    assert all(r["status_code"] == 200 for r in rows)
    assert all(r["resource_id"] == world.machine_a for r in rows)
    assert all(r["organization_id"] == world.org_a for r in rows)


async def test_stop_and_repeat_each_write_an_audit_row(world) -> None:
    """Stop answers 202 in the audit row, and an idempotent repeat writes another."""
    tools = _tools(world)
    for _ in range(2):
        result = await _call(
            tools,
            "stop_ai_sandbox",
            {"machine_id": world.machine_a, "sandbox_id": "sbx-1"},
        )
        assert not result.isError
    rows = _audit_rows(world)
    assert [r["status_code"] for r in rows] == [202, 202]
    assert all(r["resource_id"] == f"{world.machine_a}/sbx-1" for r in rows)
    assert all(r["path"] == "/mcp/admin/stop_ai_sandbox" for r in rows)


async def test_audit_insert_failure_rolls_back_put(world) -> None:
    """If the audit insert fails, the policy write is rolled back with it."""
    _force_insert_abort(world, "audit_log")
    result = await _call(
        _tools(world),
        "manage_ai_sandbox_policy",
        {"action": "put", "scope_type": "global", "document": GOOD_DOC},
    )
    assert result.isError
    assert _policy_rows(world) == []


async def test_audit_insert_failure_rolls_back_revoke(world) -> None:
    """If the audit insert fails, the machine is not revoked."""
    _force_insert_abort(world, "audit_log")
    result = await _call(
        _tools(world), "revoke_ai_sandbox_machine", {"machine_id": world.machine_a}
    )
    assert result.isError
    machines = _table(world, "ai_sandbox_machines")
    with world.db.engine.connect() as conn:
        revoked = conn.execute(
            sa.select(machines.c.revoked_at).where(machines.c.public_id == world.machine_a)
        ).scalar_one()
    assert revoked is None


async def test_audit_insert_failure_rolls_back_stop(world) -> None:
    """If the audit insert fails, the stop request is not recorded."""
    _force_insert_abort(world, "audit_log")
    result = await _call(
        _tools(world),
        "stop_ai_sandbox",
        {"machine_id": world.machine_a, "sandbox_id": "sbx-1"},
    )
    assert result.isError
    instances = _table(world, "ai_sandbox_instances")
    with world.db.engine.connect() as conn:
        requested = conn.execute(
            sa.select(instances.c.stop_requested_at).where(instances.c.sandbox_id == "sbx-1")
        ).scalar_one()
    assert requested is None


# --- M1 to M6 ----------------------------------------------------------------


async def test_policy_path_is_truncated_like_http(world) -> None:
    """A very long bad field name is cut to MAX_ERROR_FIELD_CHARS in the error."""
    long_key = "k" * 500
    bad = {**GOOD_DOC, long_key: {"x": 1}}
    with pytest.raises(PolicyError) as info:
        await _tools(world).manage_ai_sandbox_policy(
            action="put", scope_type="global", document=bad
        )
    assert len(info.value.path) <= 200


async def test_sandboxes_are_listed_newest_first(world) -> None:
    """Sandboxes order by updated_at descending, with id as the tiebreak."""
    instances = _table(world, "ai_sandbox_instances")
    machines = _table(world, "ai_sandbox_machines")
    with world.db.engine.begin() as conn:
        machine_id = conn.execute(
            sa.select(machines.c.id).where(machines.c.public_id == world.machine_a)
        ).scalar_one()
        conn.execute(
            instances.insert().values(
                machine_id=machine_id,
                sandbox_id="sbx-newer",
                agent="codex",
                state="running",
                started_at=datetime.now(),
                updated_at=datetime(2999, 1, 1),
            )
        )
    rows = await DbAiSandboxAdminService(world.db).list_sandboxes(
        org_id=world.org_a, machine_id=None, state=None, limit=50, offset=0
    )
    assert [item["sandbox_id"] for item in rows["items"]][0] == "sbx-newer"


async def test_stop_keeps_updated_at(world) -> None:
    """Requesting a stop changes stop fields only, never updated_at."""
    service = DbAiSandboxAdminService(world.db)
    before = await service.list_sandboxes(
        org_id=world.org_a, machine_id=None, state=None, limit=50, offset=0
    )
    await _call(
        _tools(world),
        "stop_ai_sandbox",
        {"machine_id": world.machine_a, "sandbox_id": "sbx-1"},
    )
    after = await service.list_sandboxes(
        org_id=world.org_a, machine_id=None, state=None, limit=50, offset=0
    )
    assert before["items"][0]["updated_at"] == after["items"][0]["updated_at"]


async def test_untrusted_text_is_described_on_every_tool_that_returns_it(world) -> None:
    """Descriptions warn that reason, matched_rule, machine name and agent are untrusted."""
    async with mcp_memory.create_connected_server_and_client_session(
        build_admin_server(_tools(world))._mcp_server
    ) as client:
        await client.initialize()
        described = {t.name: t.description or "" for t in (await client.list_tools()).tools}
    for name in (
        "search_ai_sandbox_audit",
        "list_ai_sandbox_machines",
        "list_ai_sandboxes",
    ):
        assert "untrusted" in described[name].lower(), name


async def test_policy_write_appends_revision(world) -> None:
    """A put through the tool appends a revision row; a second put appends another."""
    tools = _tools(world)
    await tools.manage_ai_sandbox_policy(action="put", scope_type="global", document=GOOD_DOC)
    await tools.manage_ai_sandbox_policy(
        action="put",
        scope_type="global",
        document=GOOD_DOC,
        expected_revision=1,
    )
    revisions = _table(world, "ai_sandbox_policy_revisions")
    with world.db.engine.connect() as conn:
        numbers = [
            r.revision
            for r in conn.execute(sa.select(revisions.c.revision).order_by(revisions.c.revision))
        ]
    assert numbers == [1, 2]
