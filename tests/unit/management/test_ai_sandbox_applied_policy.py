"""Machine lists report the policy each machine has applied.

Each machine carries ``applied_etag``, ``last_error`` and ``policy_current``. The proof test runs
the sync route, the status report, the HTTP list and the MCP list against one database, so the
etag a machine applies is the one both listings judge it by.
"""

import sqlite3
import time
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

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
        ai_sandbox=DbAiSandboxAdminService(w.db),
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


_ORG_B_DOC = {"version": 1, "resources": {"mem_mib": 512}}


async def _enroll_into(client, headers, *, team_id: int | None, name: str) -> tuple[str, str]:
    """Enroll a machine with a token minted for ``team_id`` (None for no team)."""
    token = await _issue_enrollment_token(client, headers, team_id=team_id)
    machine_id, credential, _ = await _enrolled(client, token, name=name)
    return machine_id, credential


async def _report_synced(client, credential: str) -> str:
    """Sync as the machine, report the etag it applied, and return that etag."""
    etag = (await (await _sync(client, credential)).get_json())["data"]["etag"]
    assert (await _post(client, _STATUS, credential, _status(etag))).status_code == 200
    return etag


async def test_each_org_and_no_team_machine_matches_its_own_sync_etag(
    real_db_client, team_headers, rm_headers, team_world, monkeypatch
) -> None:
    """Machines in two orgs, with and without a team, each match their own sync etag.

    The three (organisation, team) pairs have different effective policies, so a list that
    compares a machine with another pair's etag reports it stale and the test fails.
    """
    w = team_world
    admin = _admin(team_headers)
    puts = [
        {"scope_type": "global", "document": _GLOBAL_DOC},
        {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC},
        {"scope_type": "org", "organization_id": w.org["b"], "document": _ORG_B_DOC},
        {
            "scope_type": "team",
            "organization_id": w.org["a"],
            "team_id": w.t["a1"],
            "document": _TEAM_DOC,
        },
    ]
    for body in puts:
        assert (await _put(real_db_client, admin, body)).status_code == 201
    _, team_cred = await _enroll_into(
        real_db_client, rm_headers(org="a"), team_id=w.t["a1"], name="org-a-team"
    )
    _, loose_cred = await _enroll_into(
        real_db_client, rm_headers(org="a"), team_id=None, name="org-a-no-team"
    )
    _, other_cred = await _enroll_into(
        real_db_client, rm_headers(org="b"), team_id=w.t["b1"], name="org-b-team"
    )
    etags = {
        "org-a-team": await _report_synced(real_db_client, team_cred),
        "org-a-no-team": await _report_synced(real_db_client, loose_cred),
        "org-b-team": await _report_synced(real_db_client, other_cred),
    }
    assert len(set(etags.values())) == 3

    tools = _mcp_tools(w, monkeypatch)
    for listing in (await _http_list(real_db_client, admin), await _mcp_list(tools)):
        for name, etag in etags.items():
            assert listing[name]["applied_etag"] == etag
            assert listing[name]["policy_current"] is True


async def test_revoked_and_live_reporter_in_one_pair_differ(
    real_db_client, team_headers, rm_headers, team_world, monkeypatch
) -> None:
    """A revoked and a live machine in the same (organisation, team) share an etag.

    The live one is current and the revoked one is null. Ignoring revocation would make both
    true, which this test catches.
    """
    w = team_world
    admin = _admin(team_headers)
    assert (
        await _put(
            real_db_client,
            admin,
            {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC},
        )
    ).status_code == 201
    live_id, live_cred = await _enroll_into(
        real_db_client, rm_headers(org="a"), team_id=w.t["a1"], name="pair-live"
    )
    revoked_id, revoked_cred = await _enroll_into(
        real_db_client, rm_headers(org="a"), team_id=w.t["a1"], name="pair-revoked"
    )
    etag = await _report_synced(real_db_client, live_cred)
    assert await _report_synced(real_db_client, revoked_cred) == etag
    revoke = await real_db_client.post(f"{_BASE}/machines/{revoked_id}/revoke", headers=admin)
    assert revoke.status_code == 200
    machines = await _http_list(real_db_client, admin)
    assert machines["pair-live"]["policy_current"] is True
    assert machines["pair-revoked"]["applied_etag"] == etag
    assert machines["pair-revoked"]["policy_current"] is None
    mcp = await _mcp_list(_mcp_tools(w, monkeypatch))
    assert mcp["pair-live"]["policy_current"] is True
    assert mcp["pair-revoked"]["applied_etag"] == etag
    assert mcp["pair-revoked"]["policy_current"] is None
    assert live_id != revoked_id


async def test_database_error_is_503_over_http_and_raised_over_mcp(
    real_db_client, team_headers, rm_headers, team_world, monkeypatch
) -> None:
    """A real driver OperationalError while reading policies is never reported as null."""
    w = team_world
    admin = _admin(team_headers)
    assert (
        await _put(
            real_db_client,
            admin,
            {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC},
        )
    ).status_code == 201
    _, credential = await _enroll_into(
        real_db_client, rm_headers(org="a"), team_id=w.t["a1"], name="db-down"
    )
    await _report_synced(real_db_client, credential)

    def _fail(conn, cursor, statement, params, context, executemany):
        if "FROM ai_sandbox_policies" in statement:
            raise OperationalError(
                statement, params, sqlite3.OperationalError("database is locked")
            )

    event.listen(w.db.engine, "before_cursor_execute", _fail)
    try:
        resp = await real_db_client.get(_MACHINES, headers=admin)
        assert resp.status_code == 503
        tools = _mcp_tools(w, monkeypatch)
        with pytest.raises(RuntimeError):
            await _mcp_list(tools)
    finally:
        event.remove(w.db.engine, "before_cursor_execute", _fail)


async def test_mcp_reads_each_pair_once_however_many_machines(
    real_db_client, team_headers, rm_headers, team_world, monkeypatch
) -> None:
    """The MCP list reads a pair's policies once, so more machines add no policy reads."""
    w = team_world
    admin = _admin(team_headers)
    assert (
        await _put(
            real_db_client,
            admin,
            {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC},
        )
    ).status_code == 201
    _, credential = await _enroll_into(
        real_db_client, rm_headers(org="a"), team_id=w.t["a1"], name="count-first"
    )
    await _report_synced(real_db_client, credential)
    tools = _mcp_tools(w, monkeypatch)

    async def _reads_for_one_list() -> int:
        reads = {"n": 0}

        def _count(conn, cursor, statement, params, context, executemany):
            if "FROM ai_sandbox_policies" in statement:
                reads["n"] += 1

        event.listen(w.db.engine, "before_cursor_execute", _count)
        try:
            await _mcp_list(tools)
        finally:
            event.remove(w.db.engine, "before_cursor_execute", _count)
        return reads["n"]

    with_one = await _reads_for_one_list()
    for name in ("count-second", "count-third", "count-fourth"):
        _, cred = await _enroll_into(
            real_db_client, rm_headers(org="a"), team_id=w.t["a1"], name=name
        )
        await _report_synced(real_db_client, cred)
    with_four = await _reads_for_one_list()
    assert with_one > 0
    assert with_four == with_one


async def test_invalid_stored_policy_is_logged_by_scope_key_only(
    real_db_client, team_headers, rm_headers, team_world, monkeypatch, caplog
) -> None:
    """The MCP list logs the invalid scope key and never the stored document text."""
    w = team_world
    admin = _admin(team_headers)
    assert (
        await _put(real_db_client, admin, {"scope_type": "global", "document": _GLOBAL_DOC})
    ).status_code == 201
    _, credential = await _enroll_into(
        real_db_client, rm_headers(org="a"), team_id=w.t["a1"], name="log-check"
    )
    await _report_synced(real_db_client, credential)
    _corrupt_stored_document(w, "global", _CORRUPT_ORG_DOC)
    with caplog.at_level("WARNING"):
        assert (await _mcp_list(_mcp_tools(w, monkeypatch)))["log-check"]["policy_current"] is None
    assert "ai sandbox stored policy global will not parse" in caplog.text
    assert "not_a_field" not in caplog.text
