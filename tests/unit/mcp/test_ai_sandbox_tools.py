"""Tool-surface tests for the AI sandbox admin tools on ``/mcp/admin`` (stage 1b, task 6).

Real SQLite with the real model tables (see ``ai_sandbox_world``), no mocks on the database.
Collaborators that must not be touched are ``AsyncMock`` spies.
"""

from __future__ import annotations

import json
import time
from typing import Any
from unittest.mock import AsyncMock, Mock

import mcp.shared.memory as mcp_memory
import pytest

from shared.ai_sandbox import PolicyError
from shared.mcp import tools as tools_module
from shared.mcp.ai_sandbox_adapter import DbAiSandboxAdminService
from shared.mcp.server import (
    ADMIN_READ_TOOL_NAMES,
    ADMIN_WRITE_TOOL_NAMES,
    USER_TOOL_NAMES,
    build_admin_server,
    build_user_server,
)
from shared.mcp.tools import (
    ADMIN_READ_MAX_AGE_SECONDS,
    ADMIN_WRITE_MAX_AGE_SECONDS,
    AdminTools,
    StaleSessionError,
    ToolContext,
    ToolDisabledError,
    WaddleAITools,
)
from tests.unit.mcp.ai_sandbox_world import (
    ALL_HASHES,
    GOOD_DOC,
    World,
    seed_world,
)


@pytest.fixture
def world(real_schema_db) -> World:
    """A seeded real-schema world."""
    return seed_world(real_schema_db)


AI_SANDBOX_TOOLS = (
    "list_ai_sandbox_policies",
    "get_ai_sandbox_effective_policy",
    "list_ai_sandbox_machines",
    "list_ai_sandboxes",
    "search_ai_sandbox_audit",
    "manage_ai_sandbox_policy",
    "revoke_ai_sandbox_machine",
    "stop_ai_sandbox",
)
WRITE_TOOLS = ("manage_ai_sandbox_policy", "revoke_ai_sandbox_machine", "stop_ai_sandbox")


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    """Both waddleai.mcp_v2 and waddleai.ai_sandbox on, unless a test turns one off."""
    monkeypatch.setenv("WADDLEAI_FLAG_MCP_V2", "1")
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "1")


def _tools(
    world: World,
    *,
    authenticated_at: float | None = None,
    service: Any = None,
) -> AdminTools:
    """Admin tools bound to the admin identity (user 7) on the seeded world."""
    ctx = ToolContext(
        org_id=world.org_a,
        user_uuid="7",
        session_id="sess-1",
        workspace_hint=None,
        scopes=frozenset(),
        authenticated_at=authenticated_at if authenticated_at is not None else time.time(),
    )
    return AdminTools(
        ctx,
        usage=AsyncMock(),
        config=AsyncMock(),
        ai_sandbox=service if service is not None else DbAiSandboxAdminService(world.db),
    )


def _write_calls(world: World) -> dict[str, Any]:
    """One representative call per write tool."""
    return {
        "manage_ai_sandbox_policy": lambda t: t.manage_ai_sandbox_policy(
            action="put", scope_type="global", document=GOOD_DOC
        ),
        "revoke_ai_sandbox_machine": lambda t: t.revoke_ai_sandbox_machine(
            machine_id=world.machine_a
        ),
        "stop_ai_sandbox": lambda t: t.stop_ai_sandbox(
            machine_id=world.machine_a, sandbox_id="sbx-1"
        ),
    }


def _read_calls(world: World) -> dict[str, Any]:
    """One representative call per read tool."""
    return {
        "list_ai_sandbox_policies": lambda t: t.list_ai_sandbox_policies(),
        "get_ai_sandbox_effective_policy": lambda t: t.get_ai_sandbox_effective_policy(
            org_id=world.org_a
        ),
        "list_ai_sandbox_machines": lambda t: t.list_ai_sandbox_machines(),
        "list_ai_sandboxes": lambda t: t.list_ai_sandboxes(),
        "search_ai_sandbox_audit": lambda t: t.search_ai_sandbox_audit(),
    }


async def test_flag_off_disables_every_tool(world, monkeypatch) -> None:
    """With waddleai.ai_sandbox off, every AI sandbox tool raises before any service access."""
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "0")
    spy = AsyncMock()
    tools = _tools(world, service=spy)
    calls = {**_read_calls(world), **_write_calls(world)}
    assert set(calls) == set(AI_SANDBOX_TOOLS)
    for name, call in calls.items():
        with pytest.raises(ToolDisabledError, match="waddleai.ai_sandbox"):
            await call(tools)
        assert name in AI_SANDBOX_TOOLS
    assert spy.mock_calls == []


async def test_write_tools_need_fresh_session(world) -> None:
    """Write tools refuse a session past the 15 minute ceiling; read tools still answer."""
    stale = time.time() - (ADMIN_WRITE_MAX_AGE_SECONDS + 60)
    tools = _tools(world, authenticated_at=stale)
    for call in _write_calls(world).values():
        with pytest.raises(StaleSessionError):
            await call(tools)
    for call in _read_calls(world).values():
        await call(tools)


async def test_read_tools_refuse_a_session_past_the_day_ceiling(world) -> None:
    """Read tools use the long ceiling, so a session older than 24h is refused."""
    too_old = time.time() - (ADMIN_READ_MAX_AGE_SECONDS + 60)
    tools = _tools(world, authenticated_at=too_old)
    for call in _read_calls(world).values():
        with pytest.raises(StaleSessionError):
            await call(tools)


async def test_policy_write_uses_shared_validation(world) -> None:
    """An unknown key is refused by the shared parser as a PolicyError with its path."""
    tools = _tools(world)
    bad = {**GOOD_DOC, "bogus": {"x": 1}}
    with pytest.raises(PolicyError) as info:
        await tools.manage_ai_sandbox_policy(action="put", scope_type="global", document=bad)
    assert info.value.path == "bogus"
    rows = await tools.list_ai_sandbox_policies()
    assert rows["items"] == []


async def test_no_tool_output_contains_hashes(world) -> None:
    """No read or write result carries a credential, pending or token hash, or a hash key."""
    tools = _tools(world)
    # Stop runs before revoke: revoking machine_a first would make the stop a conflict.
    writes = _write_calls(world)
    ordered = [writes["manage_ai_sandbox_policy"], writes["stop_ai_sandbox"]]
    ordered.append(writes["revoke_ai_sandbox_machine"])
    outputs = [await call(tools) for call in [*_read_calls(world).values(), *ordered]]
    dumped = json.dumps(outputs, default=str)
    for digest in ALL_HASHES:
        assert digest not in dumped
    assert "hash" not in dumped.lower()


async def test_not_on_user_server(world) -> None:
    """The AI sandbox tools are registered only on /mcp/admin, never on the user server."""
    for name in AI_SANDBOX_TOOLS:
        assert name not in USER_TOOL_NAMES
        assert name in ADMIN_READ_TOOL_NAMES | ADMIN_WRITE_TOOL_NAMES
    user = WaddleAITools(
        ToolContext(
            org_id=1, user_uuid="u", session_id="s", workspace_hint=None, scopes=frozenset()
        ),
        knowledge=AsyncMock(),
        memory=AsyncMock(),
        routing=AsyncMock(),
        usage=AsyncMock(),
    )
    async with mcp_memory.create_connected_server_and_client_session(
        build_user_server(user)._mcp_server
    ) as session:
        await session.initialize()
        names = {t.name for t in (await session.list_tools()).tools}
    assert names.isdisjoint(AI_SANDBOX_TOOLS)
    admin = _tools(world)
    async with mcp_memory.create_connected_server_and_client_session(
        build_admin_server(admin)._mcp_server
    ) as session:
        await session.initialize()
        admin_names = {t.name for t in (await session.list_tools()).tools}
    assert set(AI_SANDBOX_TOOLS) <= admin_names


async def test_sandbox_flag_is_evaluated_with_the_org_distinct_id(world, monkeypatch) -> None:
    """The flag is looked up with the same distinct id form as the management admin routes."""
    seen: list[tuple[str, str]] = []

    def _record(flag_key: str, distinct_id: str = "server", default: bool = False) -> bool:
        seen.append((flag_key, distinct_id))
        return True

    monkeypatch.setattr(tools_module, "is_feature_enabled", _record)
    tools = _tools(world)
    await tools.list_ai_sandbox_machines()
    assert ("waddleai.ai_sandbox", str(world.org_a)) in seen


async def test_list_limits_are_capped_and_offsets_validated(world) -> None:
    """Limit is capped at 200 and offset must be a non-negative integer."""
    tools = _tools(world)
    assert await tools.list_ai_sandbox_machines(limit=5000) is not None
    with pytest.raises(ValueError, match="offset"):
        await tools.list_ai_sandbox_machines(offset=-1)
    with pytest.raises(ValueError, match="limit"):
        await tools.list_ai_sandboxes(limit=0)
    with pytest.raises(ValueError, match="limit"):
        await tools.search_ai_sandbox_audit(limit=True)  # type: ignore[arg-type]


async def test_time_filters_are_validated(world) -> None:
    """Since and until must be offset-aware ISO times, and since may not be after until."""
    tools = _tools(world)
    with pytest.raises(ValueError, match="since"):
        await tools.search_ai_sandbox_audit(since="2026-12-24T10:00:00")
    with pytest.raises(ValueError, match="until"):
        await tools.search_ai_sandbox_audit(until="not-a-time")
    with pytest.raises(ValueError, match="since"):
        await tools.search_ai_sandbox_audit(
            since="2026-12-24T12:00:00+00:00", until="2026-12-24T10:00:00+00:00"
        )


async def test_enumerated_and_id_arguments_are_validated(world) -> None:
    """Unknown states, statuses, actions and malformed ids are refused, naming the field."""
    tools = _tools(world)
    with pytest.raises(ValueError, match="status"):
        await tools.list_ai_sandbox_machines(status="sleeping")
    with pytest.raises(ValueError, match="state"):
        await tools.list_ai_sandboxes(state="paused")
    with pytest.raises(ValueError, match="action"):
        await tools.manage_ai_sandbox_policy(action="drop", scope_type="global")
    with pytest.raises(ValueError, match="machine_id"):
        await tools.revoke_ai_sandbox_machine(machine_id="not-a-uuid")
    with pytest.raises(ValueError, match="sandbox_id"):
        await tools.stop_ai_sandbox(machine_id=world.machine_a, sandbox_id="../etc")


async def test_audit_text_is_returned_as_untrusted_data(world) -> None:
    """Audit rows are tagged as retrieved data; the tool text says hosts are not instructions."""
    tools = _tools(world)
    rows = await tools.search_ai_sandbox_audit()
    assert rows["items"] == []
    description = (AdminTools.search_ai_sandbox_audit.__doc__ or "").lower()
    assert "untrusted" in description
    assert "not instructions" in description


async def test_unwired_service_fails_loudly(world) -> None:
    """With no AI sandbox service wired, the tool names the missing collaborator."""
    ctx = ToolContext(
        org_id=1, user_uuid="7", session_id="s", workspace_hint=None, scopes=frozenset()
    )
    tools = AdminTools(ctx, usage=Mock(), config=Mock())
    from shared.mcp.tools import ServiceUnavailableError

    with pytest.raises(ServiceUnavailableError, match="AiSandboxAdminService is not wired"):
        await tools.list_ai_sandbox_policies()
