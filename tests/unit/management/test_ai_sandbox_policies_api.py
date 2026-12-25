"""AI sandbox policy API (``/api/v1/ai-sandbox/policies``), on a real SQLite schema.

No mocks for storage, revisions, conflicts, tenancy or merging: every test runs the HTTP route
against the ``team_world`` database. The feature flag is read from its env override.
"""

from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

_BASE = "/api/v1/ai-sandbox"
_SECRET_MARKER = "SUPER-SECRET-VALUE-MUST-NOT-ECHO"  # noqa: S105 -- test marker, never a value

_GLOBAL_DOC: dict[str, Any] = {
    "version": 1,
    "network": {
        "endpoints": [
            {
                "host": "api.example.com",
                "port": 443,
                "binaries": ["/usr/bin/curl"],
                "allow_private": False,
            }
        ]
    },
    "credentials": ["github-token"],
    "resources": {"cpus": 4},
}
_ORG_DOC: dict[str, Any] = {"version": 1, "resources": {"mem_mib": 2048}}
_TEAM_DOC: dict[str, Any] = {"version": 1, "credentials": ["deploy-key"]}


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch) -> None:
    """The feature flag is default OFF; every test here runs with it ON unless it says otherwise."""
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "1")


@pytest.fixture
def rm_headers(team_world, mint_token):
    """Factory: resource_manager bearer headers for a ``team_world`` user in org ``org``."""

    def _make(user: str = "mia", org: str = "a") -> dict[str, str]:
        w = team_world
        token = mint_token(role="resource_manager", user_id=w.u[user], org_id=w.org[org])
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    return _make


def _admin(team_headers) -> dict[str, str]:
    return team_headers("boss")


def _put(client, headers, body) -> Any:
    return client.put(f"{_BASE}/policies", headers=headers, json=body)


def _rows(w, table: str) -> list[dict[str, Any]]:
    tbl = getattr(w.db, table)
    return [dict(r) for r in w.db(tbl.id > 0).select(orderby=tbl.id)]


def _policy_row(w, scope_key: str) -> dict[str, Any] | None:
    tbl = w.db.ai_sandbox_policies
    row = w.db(tbl.scope_key == scope_key).select().first()
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# Auth, scope and flag
# ---------------------------------------------------------------------------


async def test_requires_auth(real_db_client) -> None:
    """Requires auth."""
    resp = await real_db_client.get(f"{_BASE}/policies")
    assert resp.status_code == 401


async def test_user_without_scope_refused(real_db_client, team_headers) -> None:
    """User without scope refused."""
    loner = team_headers("loner")
    assert (await real_db_client.get(f"{_BASE}/policies", headers=loner)).status_code == 403
    assert (
        await _put(real_db_client, loner, {"scope_type": "global", "document": _GLOBAL_DOC})
    ).status_code == 403


async def test_flag_off_returns_404(real_db_client, team_headers, monkeypatch) -> None:
    """Flag off returns 404."""
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "0")
    resp = await real_db_client.get(f"{_BASE}/policies", headers=_admin(team_headers))
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Write authorisation and tenancy
# ---------------------------------------------------------------------------


async def test_resource_manager_cannot_write_global(real_db_client, rm_headers, team_world) -> None:
    """Resource manager cannot write global."""
    resp = await _put(
        real_db_client, rm_headers(), {"scope_type": "global", "document": _GLOBAL_DOC}
    )
    assert resp.status_code == 403
    assert _policy_row(team_world, "global") is None


async def test_resource_manager_org_id_comes_from_token(
    real_db_client, rm_headers, team_world
) -> None:
    """Resource manager org id comes from token."""
    w = team_world
    body = {"scope_type": "org", "organization_id": w.org["b"], "document": _ORG_DOC}
    resp = await _put(real_db_client, rm_headers(org="a"), body)
    assert resp.status_code == 201
    assert _policy_row(w, f"org:{w.org['a']}") is not None
    assert _policy_row(w, f"org:{w.org['b']}") is None


async def test_other_tenant_team_is_404(real_db_client, rm_headers, team_world) -> None:
    """Other tenant team is 404."""
    w = team_world
    resp = await _put(
        real_db_client,
        rm_headers(org="a"),
        {"scope_type": "team", "team_id": w.t["b1"], "document": _TEAM_DOC},
    )
    assert resp.status_code == 404
    assert _rows(w, "ai_sandbox_policies") == []


async def test_missing_and_foreign_policy_responses_are_identical(
    real_db_client, rm_headers, team_headers, team_world
) -> None:
    """Missing and foreign policy responses are identical."""
    w = team_world
    created = await _put(
        real_db_client,
        _admin(team_headers),
        {"scope_type": "org", "organization_id": w.org["b"], "document": _ORG_DOC},
    )
    foreign_id = (await created.get_json())["data"]["id"]
    headers = rm_headers(org="a")
    missing = await real_db_client.delete(f"{_BASE}/policies/999999", headers=headers)
    foreign = await real_db_client.delete(f"{_BASE}/policies/{foreign_id}", headers=headers)
    assert missing.status_code == foreign.status_code == 404
    assert await missing.get_data() == await foreign.get_data()
    missing_rev = await real_db_client.get(f"{_BASE}/policies/999999/revisions", headers=headers)
    foreign_rev = await real_db_client.get(
        f"{_BASE}/policies/{foreign_id}/revisions", headers=headers
    )
    assert missing_rev.status_code == foreign_rev.status_code == 404
    assert await missing_rev.get_data() == await foreign_rev.get_data()
    assert _policy_row(w, f"org:{w.org['b']}") is not None


# ---------------------------------------------------------------------------
# Writes: revisions, conflicts, atomicity, validation, size
# ---------------------------------------------------------------------------


async def test_stale_revision_is_409(real_db_client, team_headers, team_world) -> None:
    """Stale revision is 409."""
    w = team_world
    headers = _admin(team_headers)
    body = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    assert (await _put(real_db_client, headers, body)).status_code == 201
    stale = {**body, "expected_revision": 5}
    assert (await _put(real_db_client, headers, stale)).status_code == 409
    assert _policy_row(w, f"org:{w.org['a']}")["revision"] == 1
    fresh = {**body, "expected_revision": 1}
    assert (await _put(real_db_client, headers, fresh)).status_code == 200


async def test_create_with_nonzero_expected_revision_is_409(
    real_db_client, team_headers, team_world
) -> None:
    """Create with nonzero expected revision is 409."""
    w = team_world
    body = {
        "scope_type": "org",
        "organization_id": w.org["a"],
        "document": _ORG_DOC,
        "expected_revision": 3,
    }
    assert (await _put(real_db_client, _admin(team_headers), body)).status_code == 409
    assert _rows(w, "ai_sandbox_policies") == []


async def test_update_appends_revision(real_db_client, team_headers, team_world) -> None:
    """Update appends revision."""
    w = team_world
    headers = _admin(team_headers)
    body = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    assert (await _put(real_db_client, headers, body)).status_code == 201
    second = {**_ORG_DOC, "resources": {"mem_mib": 4096}}
    assert (await _put(real_db_client, headers, {**body, "document": second})).status_code == 200
    policy = _policy_row(w, f"org:{w.org['a']}")
    assert policy["revision"] == 2
    revs = [r for r in _rows(w, "ai_sandbox_policy_revisions") if r["policy_id"] == policy["id"]]
    assert sorted(r["revision"] for r in revs) == [1, 2]
    assert all(r["organization_id"] == w.org["a"] for r in revs)
    assert all(r["scope_key"] == f"org:{w.org['a']}" for r in revs)


async def test_revision_write_failure_leaves_policy_unchanged(
    real_db_client, team_headers, team_world
) -> None:
    """Revision write failure leaves policy unchanged."""
    w = team_world
    headers = _admin(team_headers)
    body = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    assert (await _put(real_db_client, headers, body)).status_code == 201
    before = _policy_row(w, f"org:{w.org['a']}")
    before_revs = len(_rows(w, "ai_sandbox_policy_revisions"))

    def _fail_revision_insert(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("INSERT INTO AI_SANDBOX_POLICY_REVISIONS"):
            raise OperationalError(statement, params, Exception("simulated disk error"))

    event.listen(w.db.engine, "before_cursor_execute", _fail_revision_insert)
    try:
        resp = await _put(
            real_db_client,
            headers,
            {**body, "document": {"version": 1, "resources": {"cpus": 2}}},
        )
    finally:
        event.remove(w.db.engine, "before_cursor_execute", _fail_revision_insert)
    assert resp.status_code == 503
    assert _policy_row(w, f"org:{w.org['a']}") == before
    assert len(_rows(w, "ai_sandbox_policy_revisions")) == before_revs


async def test_delete_keeps_history(real_db_client, team_headers, team_world) -> None:
    """Delete keeps history."""
    w = team_world
    headers = _admin(team_headers)
    body = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    created = await _put(real_db_client, headers, body)
    policy_id = (await created.get_json())["data"]["id"]
    resp = await real_db_client.delete(f"{_BASE}/policies/{policy_id}", headers=headers)
    assert resp.status_code == 200
    assert _policy_row(w, f"org:{w.org['a']}") is None
    tombs = [r for r in _rows(w, "ai_sandbox_policy_revisions") if r["policy_id"] == policy_id]
    assert [t["deleted"] for t in tombs] == [False, True]
    assert tombs[-1]["organization_id"] == w.org["a"]
    assert tombs[-1]["scope_key"] == f"org:{w.org['a']}"
    assert tombs[-1]["document"] is None
    # Recreating the scope makes a new policy at revision 1; the old history stays.
    again = await _put(real_db_client, headers, body)
    assert again.status_code == 201
    assert (await again.get_json())["data"]["id"] != policy_id
    assert (await again.get_json())["data"]["revision"] == 1


async def test_invalid_document_names_field(real_db_client, team_headers, team_world) -> None:
    """Invalid document names field."""
    w = team_world
    bad = {"version": 1, "resources": {"cpus": "not-a-number", "note": _SECRET_MARKER}}
    resp = await _put(
        real_db_client,
        _admin(team_headers),
        {"scope_type": "org", "organization_id": w.org["a"], "document": bad},
    )
    assert resp.status_code == 400
    assert (await resp.get_json())["field"].startswith("resources")
    assert _SECRET_MARKER not in (await resp.get_data(as_text=True))
    assert _rows(w, "ai_sandbox_policies") == []


async def test_error_field_is_truncated_to_200_characters(
    real_db_client, team_headers, team_world
) -> None:
    """Error field is truncated to 200 characters."""
    w = team_world
    long_key = "k" * 500
    bad = {"version": 1, long_key: {}}
    resp = await _put(
        real_db_client,
        _admin(team_headers),
        {"scope_type": "org", "organization_id": w.org["a"], "document": bad},
    )
    assert resp.status_code == 400
    assert len((await resp.get_json())["field"]) <= 200


async def test_oversized_body_is_413(real_db_client, team_headers, team_world) -> None:
    """Oversized body is 413."""
    w = team_world
    padding = "x" * (300 * 1024 + 1)
    body = {
        "scope_type": "org",
        "organization_id": w.org["a"],
        "document": {"version": 1, "credentials": [padding]},
    }
    resp = await _put(real_db_client, _admin(team_headers), body)
    assert resp.status_code == 413
    assert _rows(w, "ai_sandbox_policies") == []


# ---------------------------------------------------------------------------
# Effective view
# ---------------------------------------------------------------------------


async def test_effective_merges_global_org_team(real_db_client, team_headers, team_world) -> None:
    """Effective merges global org team."""
    w = team_world
    admin = _admin(team_headers)
    assert (
        await _put(real_db_client, admin, {"scope_type": "global", "document": _GLOBAL_DOC})
    ).status_code == 201
    assert (
        await _put(
            real_db_client,
            admin,
            {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC},
        )
    ).status_code == 201
    assert (
        await _put(
            real_db_client,
            admin,
            {
                "scope_type": "team",
                "organization_id": w.org["a"],
                "team_id": w.t["a1"],
                "document": _TEAM_DOC,
            },
        )
    ).status_code == 201
    resp = await real_db_client.get(
        f"{_BASE}/policies/effective?organization_id={w.org['a']}&team_id={w.t['a1']}",
        headers=admin,
    )
    assert resp.status_code == 200
    data = (await resp.get_json())["data"]
    assert data["document"]["resources"]["cpus"] == 4
    assert data["document"]["resources"]["mem_mib"] == 2048
    # Credentials are tighten-only: global and team lists intersect, leaving nothing.
    assert data["document"]["credentials"] == []
    assert len(data["etag"]) == 64
    # Global and org set network, cpus, credentials and mem; none of those is unset.
    assert "network.endpoints" not in data["unset_fields"]
    assert "credentials" not in data["unset_fields"]
    assert "resources.cpus" not in data["unset_fields"]


async def test_unset_fields_lists_fields_no_layer_sets(
    real_db_client, team_headers, team_world
) -> None:
    """Unset fields lists fields no layer sets."""
    w = team_world
    admin = _admin(team_headers)
    assert (
        await _put(real_db_client, admin, {"scope_type": "global", "document": _GLOBAL_DOC})
    ).status_code == 201
    resp = await real_db_client.get(
        f"{_BASE}/policies/effective?organization_id={w.org['a']}", headers=admin
    )
    assert resp.status_code == 200
    unset = (await resp.get_json())["data"]["unset_fields"]
    assert unset == sorted(unset)
    assert "resources.pids_max" in unset
    assert "resources.nofile" in unset
    assert "network.endpoints" not in unset
    assert "resources.cpus" not in unset


async def test_admin_effective_requires_organization_id(real_db_client, team_headers) -> None:
    """Admin effective requires organization id."""
    resp = await real_db_client.get(f"{_BASE}/policies/effective", headers=_admin(team_headers))
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Revision visibility
# ---------------------------------------------------------------------------


async def test_revisions_visibility_by_organization(
    real_db_client, rm_headers, team_headers, team_world
) -> None:
    """Revisions visibility by organization."""
    w = team_world
    admin = _admin(team_headers)
    own = await _put(
        real_db_client,
        admin,
        {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC},
    )
    foreign = await _put(
        real_db_client,
        admin,
        {"scope_type": "org", "organization_id": w.org["b"], "document": _ORG_DOC},
    )
    glob = await _put(real_db_client, admin, {"scope_type": "global", "document": _GLOBAL_DOC})
    own_id = (await own.get_json())["data"]["id"]
    foreign_id = (await foreign.get_json())["data"]["id"]
    glob_id = (await glob.get_json())["data"]["id"]

    org_a = rm_headers(org="a")
    assert (
        await real_db_client.get(f"{_BASE}/policies/{own_id}/revisions", headers=org_a)
    ).status_code == 200
    assert (
        await real_db_client.get(f"{_BASE}/policies/{glob_id}/revisions", headers=org_a)
    ).status_code == 200
    assert (
        await real_db_client.get(f"{_BASE}/policies/{foreign_id}/revisions", headers=org_a)
    ).status_code == 404
    assert (
        await real_db_client.get(f"{_BASE}/policies/{foreign_id}/revisions", headers=admin)
    ).status_code == 200


async def test_revisions_are_newest_first_and_paginated(
    real_db_client, team_headers, team_world
) -> None:
    """Revisions are newest first and paginated."""
    w = team_world
    admin = _admin(team_headers)
    body = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    created = await _put(real_db_client, admin, body)
    policy_id = (await created.get_json())["data"]["id"]
    for i in range(2):
        doc = {"version": 1, "resources": {"mem_mib": 1024 + i}}
        assert (await _put(real_db_client, admin, {**body, "document": doc})).status_code == 200
    resp = await real_db_client.get(
        f"{_BASE}/policies/{policy_id}/revisions?limit=2", headers=admin
    )
    assert resp.status_code == 200
    assert [r["revision"] for r in (await resp.get_json())["data"]] == [3, 2]
    assert (await resp.get_json())["meta"]["total"] == 3


# ---------------------------------------------------------------------------
# Strict input: scope consistency, integer bounds, fixed errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_team_id", [True, "1", -1, 0, 1.0, 2**31])
async def test_put_rejects_non_strict_team_id(
    real_db_client, team_headers, team_world, bad_team_id
) -> None:
    """Booleans, strings, floats, negatives, zero and out-of-range ids are 400, not coerced."""
    resp = await _put(
        real_db_client,
        _admin(team_headers),
        {
            "scope_type": "team",
            "organization_id": team_world.org["a"],
            "team_id": bad_team_id,
            "document": _TEAM_DOC,
        },
    )
    assert resp.status_code == 400
    assert _rows(team_world, "ai_sandbox_policies") == []


@pytest.mark.parametrize("bad_revision", [True, "1", -1, 1.0, 2**31])
async def test_put_rejects_non_strict_expected_revision(
    real_db_client, team_headers, team_world, bad_revision
) -> None:
    """expected_revision must be a strict integer in 0..2**31-1."""
    resp = await _put(
        real_db_client,
        _admin(team_headers),
        {
            "scope_type": "org",
            "organization_id": team_world.org["a"],
            "document": _ORG_DOC,
            "expected_revision": bad_revision,
        },
    )
    assert resp.status_code == 400


async def test_put_rejects_organization_id_as_boolean(
    real_db_client, team_headers, team_world
) -> None:
    """A boolean organization_id is refused rather than read as org 1."""
    resp = await _put(
        real_db_client,
        _admin(team_headers),
        {"scope_type": "org", "organization_id": True, "document": _ORG_DOC},
    )
    assert resp.status_code == 400
    assert _rows(team_world, "ai_sandbox_policies") == []


@pytest.mark.parametrize(
    "body",
    [
        {"scope_type": "global", "organization_id": 1, "document": _GLOBAL_DOC},
        {"scope_type": "global", "team_id": 1, "document": _GLOBAL_DOC},
        {"scope_type": "org", "organization_id": 1, "team_id": 1, "document": _ORG_DOC},
        {"scope_type": "team", "organization_id": 1, "document": _TEAM_DOC},
    ],
)
async def test_put_rejects_disagreeing_scope_fields(
    real_db_client, team_headers, team_world, body
) -> None:
    """Fields that do not belong to the scope type are 400, never silently applied."""
    resp = await _put(real_db_client, _admin(team_headers), body)
    assert resp.status_code == 400
    assert _rows(team_world, "ai_sandbox_policies") == []


async def test_non_admin_organization_id_is_ignored_for_team_scope(
    real_db_client, rm_headers, team_world
) -> None:
    """A non-admin's organization_id on a team write is ignored in favour of the token's org."""
    w = team_world
    resp = await _put(
        real_db_client,
        rm_headers(user="mia", org="a"),
        {
            "scope_type": "team",
            "organization_id": w.org["b"],
            "team_id": w.t["a1"],
            "document": _TEAM_DOC,
        },
    )
    assert resp.status_code == 201
    assert _policy_row(w, f"team:{w.t['a1']}")["organization_id"] == w.org["a"]


async def test_invalid_document_error_is_fixed_and_names_version(
    real_db_client, team_headers, team_world
) -> None:
    """The brief's invalid case: field is "version" and error is a fixed message."""
    resp = await _put(
        real_db_client,
        _admin(team_headers),
        {
            "scope_type": "org",
            "organization_id": team_world.org["a"],
            "document": {"version": 2, "resources": {}},
        },
    )
    body = await resp.get_json()
    assert resp.status_code == 400
    assert body["field"] == "version"
    assert body["error"] == "Invalid policy document"


# ---------------------------------------------------------------------------
# Path and query integers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", ["0", "99999999999999999999999"])
async def test_out_of_range_path_ids_are_404(real_db_client, team_headers, bad_id) -> None:
    """Out-of-range path ids answer the standard 404, never 500."""
    headers = _admin(team_headers)
    assert (
        await real_db_client.delete(f"{_BASE}/policies/{bad_id}", headers=headers)
    ).status_code == 404
    assert (
        await real_db_client.get(f"{_BASE}/policies/{bad_id}/revisions", headers=headers)
    ).status_code == 404


@pytest.mark.parametrize(
    "query", ["organization_id=-1", "organization_id=99999999999", "organization_id=1&team_id=0"]
)
async def test_out_of_range_query_ids_are_400(real_db_client, team_headers, query) -> None:
    """Out-of-range query integers on /effective are 400."""
    resp = await real_db_client.get(
        f"{_BASE}/policies/effective?{query}", headers=_admin(team_headers)
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Effective: team and org tenancy, org override
# ---------------------------------------------------------------------------


async def test_effective_foreign_or_missing_team_is_404(
    real_db_client, team_headers, rm_headers, team_world
) -> None:
    """A team outside the org, or an unknown team, is 404 for admins and members alike."""
    w = team_world
    admin = _admin(team_headers)
    foreign = f"organization_id={w.org['a']}&team_id={w.t['b1']}"
    missing = f"organization_id={w.org['a']}&team_id=999999"
    for query in (foreign, missing):
        assert (
            await real_db_client.get(f"{_BASE}/policies/effective?{query}", headers=admin)
        ).status_code == 404
    rm = rm_headers(user="mia", org="a")
    assert (
        await real_db_client.get(f"{_BASE}/policies/effective?team_id={w.t['b1']}", headers=rm)
    ).status_code == 404
    assert (
        await real_db_client.get(f"{_BASE}/policies/effective?team_id=999999", headers=rm)
    ).status_code == 404


async def test_non_admin_organization_id_override_is_ignored_on_effective(
    real_db_client, team_headers, rm_headers, team_world
) -> None:
    """A non-admin asking for another org still gets their own org's merged policy."""
    w = team_world
    admin = _admin(team_headers)
    await _put(
        real_db_client,
        admin,
        {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC},
    )
    await _put(
        real_db_client,
        admin,
        {
            "scope_type": "org",
            "organization_id": w.org["b"],
            "document": {"version": 1, "resources": {"mem_mib": 8192}},
        },
    )
    resp = await real_db_client.get(
        f"{_BASE}/policies/effective?organization_id={w.org['b']}",
        headers=rm_headers(user="mia", org="a"),
    )
    assert resp.status_code == 200
    assert (await resp.get_json())["data"]["document"]["resources"]["mem_mib"] == 2048


# ---------------------------------------------------------------------------
# Delete and list visibility
# ---------------------------------------------------------------------------


async def test_non_admin_cannot_delete_global_policy(
    real_db_client, team_headers, rm_headers, team_world
) -> None:
    """Deleting the global policy is 403 for a non-admin, and the policy survives."""
    created = await _put(
        real_db_client, _admin(team_headers), {"scope_type": "global", "document": _GLOBAL_DOC}
    )
    global_id = (await created.get_json())["data"]["id"]
    resp = await real_db_client.delete(
        f"{_BASE}/policies/{global_id}", headers=rm_headers(user="mia", org="a")
    )
    assert resp.status_code == 403
    assert _policy_row(team_world, "global") is not None


async def test_list_omits_foreign_org_rows(
    real_db_client, team_headers, rm_headers, team_world
) -> None:
    """A non-admin's list has their org's rows and global, never another org's."""
    w = team_world
    admin = _admin(team_headers)
    await _put(real_db_client, admin, {"scope_type": "global", "document": _GLOBAL_DOC})
    await _put(
        real_db_client,
        admin,
        {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC},
    )
    await _put(
        real_db_client,
        admin,
        {"scope_type": "org", "organization_id": w.org["b"], "document": _ORG_DOC},
    )
    resp = await real_db_client.get(f"{_BASE}/policies", headers=rm_headers(user="mia", org="a"))
    keys = {row["scope_key"] for row in (await resp.get_json())["data"]}
    assert keys == {"global", f"org:{w.org['a']}"}


# ---------------------------------------------------------------------------
# Stored documents that no longer parse
# ---------------------------------------------------------------------------


def _corrupt_stored_document(w, scope_key: str, raw: str) -> None:
    """Overwrite a stored document with text that no longer parses, bypassing the API."""
    with w.db.engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE ai_sandbox_policies SET document = ? WHERE scope_key = ?", (raw, scope_key)
        )


async def test_stored_invalid_policy_is_500_on_effective(
    real_db_client, team_headers, team_world
) -> None:
    """A stored document that fails parsing answers 500 with a fixed code, never skips the layer."""
    w = team_world
    await _put(
        real_db_client, _admin(team_headers), {"scope_type": "global", "document": _GLOBAL_DOC}
    )
    _corrupt_stored_document(w, "global", '{"version": 1, "resources": {"cpus": "bad"}}')
    resp = await real_db_client.get(
        f"{_BASE}/policies/effective?organization_id={w.org['a']}", headers=_admin(team_headers)
    )
    assert resp.status_code == 500
    assert await resp.get_json() == {"error": "stored_policy_invalid"}


def test_load_layers_returns_policies_and_raises_stored_error(team_world) -> None:
    """load_layers returns SandboxPolicy objects; a bad stored layer raises StoredPolicyError."""
    from services.management.app.api.v1._ai_sandbox_common import (
        StoredPolicyError,
        load_layers,
    )
    from shared.ai_sandbox import SandboxPolicy

    w = team_world
    with w.db.engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO ai_sandbox_policies (scope_type, scope_key, organization_id, team_id, "
            "document, revision, updated_by, created_at, updated_at) "
            "VALUES ('global', 'global', NULL, NULL, ?, 1, NULL, ?, ?)",
            ('{"version": 1}', "2026-01-01 00:00:00", "2026-01-01 00:00:00"),
        )
    layers = load_layers(w.db, w.org["a"], None)
    assert layers and all(isinstance(layer, SandboxPolicy) for layer in layers)

    _corrupt_stored_document(w, "global", '{"version": 1, "resources": {"cpus": "bad"}}')
    with pytest.raises(StoredPolicyError) as excinfo:
        load_layers(w.db, w.org["a"], None)
    assert excinfo.value.scope_key == "global"
    assert excinfo.value.path == "resources.cpus"


# ---------------------------------------------------------------------------
# Conflicts: racing writers and stale rowcounts
# ---------------------------------------------------------------------------


async def test_racing_create_unique_violation_is_409(
    real_db_client, team_headers, team_world
) -> None:
    """A second writer creating the same scope between read and insert gives 409, not 500."""
    w = team_world
    org_id = w.org["a"]
    racer_sql = (
        "INSERT INTO ai_sandbox_policies (scope_type, scope_key, organization_id, team_id, "
        "document, revision, updated_by, created_at, updated_at) "
        "VALUES ('org', ?, ?, NULL, ?, 1, NULL, ?, ?)"
    )
    now = "2026-01-01 00:00:00"

    def _race_first_insert(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("INSERT INTO AI_SANDBOX_POLICIES "):
            cursor.execute(racer_sql, (f"org:{org_id}", org_id, '{"version": 1}', now, now))

    event.listen(w.db.engine, "before_cursor_execute", _race_first_insert)
    try:
        resp = await _put(
            real_db_client,
            _admin(team_headers),
            {"scope_type": "org", "organization_id": org_id, "document": _ORG_DOC},
        )
    finally:
        event.remove(w.db.engine, "before_cursor_execute", _race_first_insert)
    # The competing row is inserted inside the same transaction, so the unique violation rolls
    # back both rows. Nothing is left behind.
    assert resp.status_code == 409
    assert _rows(w, "ai_sandbox_policies") == []


async def test_update_rowcount_mismatch_is_409(real_db_client, team_headers, team_world) -> None:
    """If the revision moves between read and update, the update touches no row and gives 409."""
    w = team_world
    headers = _admin(team_headers)
    body = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    assert (await _put(real_db_client, headers, body)).status_code == 201

    def _bump_before_update(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE AI_SANDBOX_POLICIES "):
            cursor.execute(
                "UPDATE ai_sandbox_policies SET revision = revision + 1 WHERE scope_key = ?",
                (f"org:{w.org['a']}",),
            )

    event.listen(w.db.engine, "before_cursor_execute", _bump_before_update)
    try:
        resp = await _put(real_db_client, headers, {**body, "document": {"version": 1}})
    finally:
        event.remove(w.db.engine, "before_cursor_execute", _bump_before_update)
    assert resp.status_code == 409
    assert _policy_row(w, f"org:{w.org['a']}")["document"] == _ORG_DOC


async def test_delete_rowcount_mismatch_is_409(real_db_client, team_headers, team_world) -> None:
    """A policy that changed under a delete is not removed; the caller gets 409."""
    w = team_world
    headers = _admin(team_headers)
    created = await _put(
        real_db_client,
        headers,
        {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC},
    )
    policy_id = (await created.get_json())["data"]["id"]

    def _bump_before_delete(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("DELETE FROM AI_SANDBOX_POLICIES "):
            cursor.execute(
                "UPDATE ai_sandbox_policies SET revision = revision + 1 WHERE id = ?", (policy_id,)
            )

    event.listen(w.db.engine, "before_cursor_execute", _bump_before_delete)
    try:
        resp = await real_db_client.delete(f"{_BASE}/policies/{policy_id}", headers=headers)
    finally:
        event.remove(w.db.engine, "before_cursor_execute", _bump_before_delete)
    assert resp.status_code == 409
    assert _policy_row(w, f"org:{w.org['a']}") is not None
