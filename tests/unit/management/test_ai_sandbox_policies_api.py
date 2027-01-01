"""AI sandbox policy API (``/api/v1/ai-sandbox/policies``): core behaviour, on a real SQLite schema.

Auth and flag gating, create and update with revisions, delete with history, merged effective
policy and revision listing. Input validation, tenancy, stored-policy and conflict cases live in
``test_ai_sandbox_policies_edge.py``. Shared fixtures are in ``ai_sandbox_fixtures.py``.
"""

from tests.unit.management.ai_sandbox_fixtures import (
    _BASE,
    _GLOBAL_DOC,
    _ORG_DOC,
    _TEAM_DOC,
    _admin,
    _flag_on,  # noqa: F401
    _live_policy,
    _policy_row,
    _put,
    _rows,
)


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


async def test_update_appends_revision(real_db_client, team_headers, team_world) -> None:
    """Update appends revision."""
    w = team_world
    headers = _admin(team_headers)
    body = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    assert (await _put(real_db_client, headers, body)).status_code == 201
    second = {**_ORG_DOC, "resources": {"mem_mib": 4096}}
    second_body = {**body, "document": second, "expected_revision": 1}
    assert (await _put(real_db_client, headers, second_body)).status_code == 200
    policy = _live_policy(w, f"org:{w.org['a']}")
    assert policy["revision"] == 2
    revs = [r for r in _rows(w, "ai_sandbox_policy_revisions") if r["policy_id"] == policy["id"]]
    assert sorted(r["revision"] for r in revs) == [1, 2]
    assert all(r["organization_id"] == w.org["a"] for r in revs)
    assert all(r["scope_key"] == f"org:{w.org['a']}" for r in revs)


async def test_delete_keeps_history(real_db_client, team_headers, team_world) -> None:
    """Delete keeps history."""
    w = team_world
    headers = _admin(team_headers)
    body = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    created = await _put(real_db_client, headers, body)
    policy_id = (await created.get_json())["data"]["id"]
    resp = await real_db_client.delete(
        f"{_BASE}/policies/{policy_id}?expected_revision=1", headers=headers
    )
    assert resp.status_code == 200
    assert _policy_row(w, f"org:{w.org['a']}") is None
    tombs = [r for r in _rows(w, "ai_sandbox_policy_revisions") if r["policy_id"] == policy_id]
    assert [t["deleted"] for t in tombs] == [False, True]
    assert tombs[-1]["organization_id"] == w.org["a"]
    assert tombs[-1]["scope_key"] == f"org:{w.org['a']}"
    assert tombs[-1]["document"] is None
    # Recreating the scope continues after the tombstone (revision 2): revision 3.
    again = await _put(real_db_client, headers, body)
    assert again.status_code == 201
    assert (await again.get_json())["data"]["id"] != policy_id
    assert (await again.get_json())["data"]["revision"] == 3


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
        revision = 1 + i
        bump = {**body, "document": doc, "expected_revision": revision}
        assert (await _put(real_db_client, admin, bump)).status_code == 200
    resp = await real_db_client.get(
        f"{_BASE}/policies/{policy_id}/revisions?limit=2", headers=admin
    )
    assert resp.status_code == 200
    assert [r["revision"] for r in (await resp.get_json())["data"]] == [3, 2]
    assert (await resp.get_json())["meta"]["total"] == 3
