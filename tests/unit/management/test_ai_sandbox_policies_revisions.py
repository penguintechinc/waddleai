"""AI sandbox policy writes must name the revision they change.

A PUT with no positive ``expected_revision`` creates only. A DELETE requires a positive
``expected_revision`` query parameter. Stale and foreign writes never change a stored policy.
"""

import asyncio

import pytest

from tests.unit.management.ai_sandbox_fixtures import (
    _BASE,
    _ORG_DOC,
    _admin,
    _flag_on,  # noqa: F401
    _live_policy,
    _policy_row,
    _put,
    _rows,
)


def _org_body(w, **extra):
    return {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC, **extra}


async def _create_org(client, headers, w) -> dict:
    resp = await _put(client, headers, _org_body(w))
    assert resp.status_code == 201
    return (await resp.get_json())["data"]


@pytest.mark.parametrize("revision", [None, 0], ids=["null", "zero"])
async def test_put_without_positive_revision_on_existing_scope_is_409(
    real_db_client, team_headers, team_world, revision
) -> None:
    """An overwrite that names no revision is refused, and the stored policy is untouched."""
    w = team_world
    headers = _admin(team_headers)
    await _create_org(real_db_client, headers, w)
    before = _policy_row(w, f"org:{w.org['a']}")
    resp = await _put(
        real_db_client,
        headers,
        _org_body(
            w, document={"version": 1, "resources": {"mem_mib": 1}}, expected_revision=revision
        ),
    )
    assert resp.status_code == 409
    assert _policy_row(w, f"org:{w.org['a']}") == before


async def test_put_with_revision_key_missing_on_existing_scope_is_409(
    real_db_client, team_headers, team_world
) -> None:
    """Leaving ``expected_revision`` out entirely is the same refusal as sending null."""
    w = team_world
    headers = _admin(team_headers)
    await _create_org(real_db_client, headers, w)
    before = _policy_row(w, f"org:{w.org['a']}")
    body = {"scope_type": "org", "organization_id": w.org["a"], "document": {"version": 1}}
    assert (await _put(real_db_client, headers, body)).status_code == 409
    assert _policy_row(w, f"org:{w.org['a']}") == before
    assert len(_rows(w, "ai_sandbox_policy_revisions")) == 1


@pytest.mark.parametrize("revision", [None, 0], ids=["null", "zero"])
async def test_put_without_positive_revision_creates_an_empty_scope(
    real_db_client, team_headers, team_world, revision
) -> None:
    """With no policy at the scope yet, null or zero creates revision 1."""
    w = team_world
    resp = await _put(
        real_db_client, _admin(team_headers), _org_body(w, expected_revision=revision)
    )
    assert resp.status_code == 201
    _row = _policy_row(w, f"org:{w.org['a']}")
    assert _row is not None
    assert _row["revision"] == 1


async def test_concurrent_creates_give_one_201_and_one_409(
    real_db_client, team_headers, team_world
) -> None:
    """Two creates of the same scope at once: exactly one wins, the other is a conflict."""
    w = team_world
    headers = _admin(team_headers)
    first, second = await asyncio.gather(
        _put(real_db_client, headers, _org_body(w)),
        _put(real_db_client, headers, _org_body(w)),
    )
    assert sorted([first.status_code, second.status_code]) == [201, 409]
    assert len(_rows(w, "ai_sandbox_policies")) == 1
    _row = _policy_row(w, f"org:{w.org['a']}")
    assert _row is not None
    assert _row["revision"] == 1


async def test_delete_without_expected_revision_is_400_naming_the_field(
    real_db_client, team_headers, team_world
) -> None:
    """A DELETE with no query parameter is refused, names the field, and removes nothing."""
    w = team_world
    headers = _admin(team_headers)
    policy_id = (await (await _put(real_db_client, headers, _org_body(w))).get_json())["data"]["id"]
    resp = await real_db_client.delete(f"{_BASE}/policies/{policy_id}", headers=headers)
    assert resp.status_code == 400
    body = await resp.get_json()
    assert body["field"] == "expected_revision"
    assert _policy_row(w, f"org:{w.org['a']}") is not None


@pytest.mark.parametrize(
    "raw",
    ["", "0", "-1", "1.0", "1e3", "abc", " 1", "+1", "2147483648", "true"],
)
async def test_delete_with_invalid_expected_revision_is_400(
    real_db_client, team_headers, team_world, raw
) -> None:
    """The query integer is parsed as strictly as the other query integers; nothing is deleted."""
    w = team_world
    headers = _admin(team_headers)
    policy_id = (await (await _put(real_db_client, headers, _org_body(w))).get_json())["data"]["id"]
    resp = await real_db_client.delete(
        f"{_BASE}/policies/{policy_id}?expected_revision={raw}", headers=headers
    )
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "expected_revision"
    assert _policy_row(w, f"org:{w.org['a']}") is not None


async def test_delete_with_stale_expected_revision_is_409(
    real_db_client, team_headers, team_world
) -> None:
    """A revision that is not the current one refuses the delete and keeps the policy."""
    w = team_world
    headers = _admin(team_headers)
    policy_id = (await (await _put(real_db_client, headers, _org_body(w))).get_json())["data"]["id"]
    resp = await real_db_client.delete(
        f"{_BASE}/policies/{policy_id}?expected_revision=7", headers=headers
    )
    assert resp.status_code == 409
    assert _policy_row(w, f"org:{w.org['a']}") is not None


async def test_delete_with_current_expected_revision_removes_the_policy(
    real_db_client, team_headers, team_world
) -> None:
    """The current revision in the query removes the policy and writes a tombstone."""
    w = team_world
    headers = _admin(team_headers)
    policy_id = (await (await _put(real_db_client, headers, _org_body(w))).get_json())["data"]["id"]
    resp = await real_db_client.delete(
        f"{_BASE}/policies/{policy_id}?expected_revision=1", headers=headers
    )
    assert resp.status_code == 200
    assert _policy_row(w, f"org:{w.org['a']}") is None


async def _foreign_policy_id(client, team_headers, w) -> int:
    """A policy in organisation b, created by the platform admin."""
    body = {"scope_type": "org", "organization_id": w.org["b"], "document": _ORG_DOC}
    return (await (await _put(client, _admin(team_headers), body)).get_json())["data"]["id"]


async def test_delete_revision_is_checked_before_lookup(
    real_db_client, team_headers, rm_headers, team_world
) -> None:
    """A missing id and a foreign id get the same 400 when no revision is given.

    A non-admin in org a asks about an org b policy. The 400 comes before the lookup, so it
    says nothing about whether the policy exists or belongs to another organisation.
    """
    headers = rm_headers(org="a")
    missing = await real_db_client.delete(f"{_BASE}/policies/999999", headers=headers)
    assert missing.status_code == 400
    assert (await missing.get_json())["field"] == "expected_revision"
    foreign_id = await _foreign_policy_id(real_db_client, team_headers, team_world)
    foreign = await real_db_client.delete(f"{_BASE}/policies/{foreign_id}", headers=headers)
    assert foreign.status_code == 400
    assert (await foreign.get_json()) == (await missing.get_json())


async def test_recreated_scope_continues_past_deleted_revisions_http(
    real_db_client, team_headers, team_world
) -> None:
    """A recreated scope continues after its tombstone; an old revision number matches nothing.

    Revisions 1 (create), 2 (update) and 3 (tombstone) exist for the scope. The recreate must
    be revision 4, so a stale ``expected_revision=1`` cannot overwrite the new policy.
    """
    w = team_world
    headers = _admin(team_headers)
    scope = f"org:{w.org['a']}"
    policy_id = (await (await _put(real_db_client, headers, _org_body(w))).get_json())["data"]["id"]
    assert (
        await _put(real_db_client, headers, _org_body(w, expected_revision=1))
    ).status_code == 200
    url = f"{_BASE}/policies/{policy_id}?expected_revision=2"
    assert (await real_db_client.delete(url, headers=headers)).status_code == 200
    assert (await _put(real_db_client, headers, _org_body(w))).status_code == 201
    assert _live_policy(w, scope)["revision"] == 4
    recreated = {"version": 1, "resources": {"mem_mib": 7}}
    stale = _org_body(w, document=recreated, expected_revision=1)
    assert (await _put(real_db_client, headers, stale)).status_code == 409
    assert _live_policy(w, scope)["document"] != recreated
