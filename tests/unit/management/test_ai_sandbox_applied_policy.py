"""Machine lists report the policy each machine has applied.

Each machine carries ``applied_etag``, ``last_error`` and ``policy_current``. The proof test runs
the sync route, the status report, the HTTP list and the MCP list against one database, so the
etag a machine applies is the one both listings judge it by.
"""

import time
from typing import Any, cast
from unittest.mock import AsyncMock

from sqlalchemy import event

from shared.mcp.ai_sandbox_adapter import DbAiSandboxAdminService
from shared.mcp.tools import AdminTools, ToolContext
from tests.unit.management.ai_sandbox_agent_helpers import _STATUS, _post, _status, _sync
from tests.unit.management.ai_sandbox_fixtures import (
    _BASE,
    _CORRUPT_ORG_DOC,
    _GLOBAL_DOC,
    _ORG_DOC,
    _TEAM_DOC,
    _admin,
    _corrupt_stored_document,
    _flag_on,  # noqa: F401
    _issue_enrollment_token,
    _put,
)
from tests.unit.management.test_ai_sandbox_agent_auth import _enrolled

_MACHINES = f"{_BASE}/machines"


async def _enroll(client, rm_headers, w, team: str, name: str) -> tuple[str, str, dict]:
    """Enroll a machine into team ``team`` and return (machine_id, credential, data)."""
    token = await _issue_enrollment_token(client, rm_headers(org="a"), team_id=w.t[team])
    return await _enrolled(client, token, name=name)


async def _http_list(client, headers) -> dict[str, dict]:
    resp = await client.get(_MACHINES, headers=headers)
    assert resp.status_code == 200
    return {m["name"]: m for m in (await resp.get_json())["data"]}


def _mcp_tools(w, monkeypatch) -> AdminTools:
    """Admin MCP tools over the same database the HTTP routes use."""
    monkeypatch.setenv("WADDLEAI_FLAG_MCP_V2", "1")
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "1")
    ctx = ToolContext(
        org_id=w.org["a"],
        user_uuid="7",
        session_id="sess-applied",
        workspace_hint=None,
        scopes=frozenset(),
        authenticated_at=time.time(),
    )
    return AdminTools(
        ctx,
        usage=AsyncMock(),
        config=AsyncMock(),
        ai_sandbox=cast(Any, DbAiSandboxAdminService(w.db)),
    )


async def _mcp_list(tools: AdminTools) -> dict[str, dict]:
    data = await tools.list_ai_sandbox_machines(limit=200)
    return {m["name"]: m for m in data["items"]}


async def test_applied_etag_is_current_then_stale_over_http_and_mcp(
    real_db_client, team_headers, rm_headers, team_world, monkeypatch
) -> None:
    """A machine that applies the sync etag is current; a policy change makes it stale.

    The HTTP list and the MCP list return the same answer at each step.
    """
    w = team_world
    admin = _admin(team_headers)
    org_body = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    assert (await _put(real_db_client, admin, org_body)).status_code == 201
    _, credential, _ = await _enroll(real_db_client, rm_headers, w, "a1", "box-proof")
    tools = _mcp_tools(w, monkeypatch)

    synced = await _sync(real_db_client, credential)
    assert synced.status_code == 200
    first_etag = (await synced.get_json())["data"]["etag"]
    report = await _post(real_db_client, _STATUS, credential, _status(first_etag))
    assert report.status_code == 200

    assert (await _http_list(real_db_client, admin))["box-proof"]["applied_etag"] == first_etag
    assert (await _http_list(real_db_client, admin))["box-proof"]["policy_current"] is True
    assert (await _mcp_list(tools))["box-proof"]["policy_current"] is True

    # A team layer tightens the effective policy, so the applied etag is no longer current.
    team_body = {
        "scope_type": "team",
        "organization_id": w.org["a"],
        "team_id": w.t["a1"],
        "document": _TEAM_DOC,
    }
    assert (await _put(real_db_client, admin, team_body)).status_code == 201
    assert (await _http_list(real_db_client, admin))["box-proof"]["policy_current"] is False
    assert (await _mcp_list(tools))["box-proof"]["policy_current"] is False

    # The machine syncs, applies the new etag, and is current again on both surfaces.
    second_etag = (await (await _sync(real_db_client, credential)).get_json())["data"]["etag"]
    assert second_etag != first_etag
    report = await _post(real_db_client, _STATUS, credential, _status(second_etag))
    assert report.status_code == 200
    assert (await _http_list(real_db_client, admin))["box-proof"]["policy_current"] is True
    assert (await _mcp_list(tools))["box-proof"]["policy_current"] is True


async def test_never_reported_and_revoked_machines_are_null(
    real_db_client, team_headers, rm_headers, team_world
) -> None:
    """No applied etag, or a revoked machine, gives null rather than a comparison."""
    w = team_world
    admin = _admin(team_headers)
    await _enroll(real_db_client, rm_headers, w, "a1", "never")
    machine_id, credential, _ = await _enroll(real_db_client, rm_headers, w, "a1", "revoked")
    assert (await _post(real_db_client, _STATUS, credential, _status("f" * 64))).status_code == 200
    revoke = await real_db_client.post(f"{_BASE}/machines/{machine_id}/revoke", headers=admin)
    assert revoke.status_code == 200
    machines = await _http_list(real_db_client, admin)
    assert machines["never"]["applied_etag"] is None
    assert machines["never"]["last_error"] is None
    assert machines["never"]["policy_current"] is None
    assert machines["revoked"]["applied_etag"] == "f" * 64
    assert machines["revoked"]["policy_current"] is None


async def test_last_error_is_reported_as_stored(
    real_db_client, team_headers, rm_headers, team_world
) -> None:
    """A status report's last_error comes back with the machine, unchanged as text."""
    w = team_world
    _, credential, _ = await _enroll(real_db_client, rm_headers, w, "a1", "erring")
    body = _status(None, last_error="policy apply failed")
    assert (await _post(real_db_client, _STATUS, credential, body)).status_code == 200
    machine = (await _http_list(real_db_client, _admin(team_headers)))["erring"]
    assert machine["last_error"] == "policy apply failed"
    assert machine["applied_etag"] is None
    assert machine["policy_current"] is None


async def test_invalid_stored_policy_gives_null_and_does_not_break_the_list(
    real_db_client, team_headers, rm_headers, team_world, monkeypatch
) -> None:
    """A stored layer that no longer parses yields policy_current null on both surfaces."""
    w = team_world
    admin = _admin(team_headers)
    assert (
        await _put(real_db_client, admin, {"scope_type": "global", "document": _GLOBAL_DOC})
    ).status_code == 201
    _, credential, _ = await _enroll(real_db_client, rm_headers, w, "a1", "broken")
    assert (await _post(real_db_client, _STATUS, credential, _status("e" * 64))).status_code == 200
    _corrupt_stored_document(w, "global", _CORRUPT_ORG_DOC)
    machine = (await _http_list(real_db_client, admin))["broken"]
    assert machine["applied_etag"] == "e" * 64
    assert machine["policy_current"] is None
    assert (await _mcp_list(_mcp_tools(w, monkeypatch)))["broken"]["policy_current"] is None


async def test_effective_etag_is_read_once_per_pair(
    real_db_client, team_headers, rm_headers, team_world
) -> None:
    """More machines in the same (organisation, team) add no extra policy reads to the list."""
    w = team_world
    admin = _admin(team_headers)
    org_body = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    assert (await _put(real_db_client, admin, org_body)).status_code == 201
    _, credential, _ = await _enroll(real_db_client, rm_headers, w, "a1", "first")
    assert (await _post(real_db_client, _STATUS, credential, _status("a" * 64))).status_code == 200

    async def _policy_reads_for_one_list() -> int:
        reads = {"n": 0}

        def _count(conn, cursor, statement, params, context, executemany):
            if "FROM ai_sandbox_policies" in statement:
                reads["n"] += 1

        event.listen(w.db.engine, "before_cursor_execute", _count)
        try:
            resp = await real_db_client.get(_MACHINES, headers=admin)
            assert resp.status_code == 200
        finally:
            event.remove(w.db.engine, "before_cursor_execute", _count)
        return reads["n"]

    with_one = await _policy_reads_for_one_list()
    for name in ("second", "third", "fourth"):
        _, cred, _ = await _enroll(real_db_client, rm_headers, w, "a1", name)
        assert (await _post(real_db_client, _STATUS, cred, _status("a" * 64))).status_code == 200
    with_four = await _policy_reads_for_one_list()
    assert with_one > 0
    assert with_four == with_one
