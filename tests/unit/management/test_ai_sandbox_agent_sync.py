"""Machine policy sync: ``GET /agent/sync``, through the real routes on ``team_world``."""

import re
from datetime import datetime

from services.management.app.api.v1 import ai_sandbox_agent as agent
from services.management.app.api.v1.ai_sandbox_agent_sync import sync_digest
from shared.ai_sandbox import effective_document, merge_policies, parse_policy, policy_etag
from tests.unit.management.ai_sandbox_agent_helpers import (
    _ETAG_RE,
    _STATUS,
    _machine_for,
    _post,
    _publish_policies,
    _sandbox,
    _status,
    _sync,
)
from tests.unit.management.ai_sandbox_fixtures import (
    _BASE,
    _CORRUPT_ORG_DOC,
    _GLOBAL_DOC,
    _ORG_DOC,
    _TEAM_DOC,
    _corrupt_stored_document,
    _flag_on,  # noqa: F401 -- autouse flag fixture, applies only when imported
    _put,
)
from tests.unit.management.test_ai_sandbox_agent_auth import _set

# --------------------------------------------------------------------------- sync


async def test_sync_returns_merged_policy(
    real_db_client, rm_headers, team_world, team_headers
) -> None:
    """The policy is the merge of the global, org and team layers, with the fixed poll values."""
    w = team_world
    await _publish_policies(real_db_client, w, team_headers)
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"), {"team_id": w.t["a1"]})
    resp = await _sync(real_db_client, credential)
    assert resp.status_code == 200
    body = await resp.get_json()
    assert body["status"] == "success"
    data = body["data"]
    layers = [parse_policy(_GLOBAL_DOC), parse_policy(_ORG_DOC), parse_policy(_TEAM_DOC)]
    expected = effective_document(merge_policies(layers))
    assert data["policy"] == expected
    assert data["etag"] == policy_etag(expected)
    assert data["poll_interval_s"] == 300
    assert data["max_stale_s"] == 604800
    assert data["stop_sandbox_ids"] == []
    assert re.fullmatch(_ETAG_RE, resp.headers["ETag"])
    assert resp.headers["ETag"] == f'"{sync_digest(data["etag"], data["stop_sandbox_ids"])}"'


async def test_sync_304_when_unchanged(
    real_db_client, rm_headers, team_world, team_headers
) -> None:
    """A repeat poll with the ETag from the last 200 gets 304, no body, and the same ETag."""
    await _publish_policies(real_db_client, team_world, team_headers)
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    first = await _sync(real_db_client, credential)
    etag = first.headers["ETag"]
    again = await _sync(real_db_client, credential, if_none_match=etag)
    assert again.status_code == 304
    assert again.headers["ETag"] == etag
    assert await again.get_data() == b""


async def test_pending_stop_defeats_304(
    real_db_client, rm_headers, team_world, team_headers
) -> None:
    """A stop request changes the ETag, so a poll that held the old ETag gets the 200 again."""
    await _publish_policies(real_db_client, team_world, team_headers)
    rm = rm_headers(org="a")
    machine_id, credential = await _machine_for(real_db_client, rm)
    etag = (await _sync(real_db_client, credential)).headers["ETag"]
    applied = (await (await _sync(real_db_client, credential)).get_json())["data"]["etag"]
    await _post(real_db_client, _STATUS, credential, _status(applied, _sandbox("s1")))
    stop = await real_db_client.post(
        f"{_BASE}/machines/{machine_id}/sandboxes/s1/stop", headers=rm, json={}
    )
    assert stop.status_code == 202
    resp = await _sync(real_db_client, credential, if_none_match=etag)
    assert resp.status_code == 200
    data = (await resp.get_json())["data"]
    assert data["stop_sandbox_ids"] == ["s1"]
    assert resp.headers["ETag"] != etag


async def test_if_none_match_forms_are_understood(
    real_db_client, rm_headers, team_world, team_headers
) -> None:
    """Quoted, weak, comma-list and wildcard If-None-Match values are all compared correctly."""
    await _publish_policies(real_db_client, team_world, team_headers)
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    etag = (await _sync(real_db_client, credential)).headers["ETag"]
    forms = [f"W/{etag}", f'"other", {etag}', "*"]
    for value in forms:
        resp = await _sync(real_db_client, credential, if_none_match=value)
        assert resp.status_code == 304, value
    for value in ('"other"', ""):
        resp = await _sync(real_db_client, credential, if_none_match=value)
        assert resp.status_code == 200, value


async def test_sync_flag_off_is_503(real_db_client, rm_headers, team_world, monkeypatch) -> None:
    """With the flag off the sync answers 503 feature_disabled and reads nothing."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    monkeypatch.setattr(agent, "is_feature_enabled", lambda *a, **k: False)
    resp = await _sync(real_db_client, credential)
    assert resp.status_code == 503
    assert await resp.get_json() == {"error": "feature_disabled"}


async def test_sync_database_error_is_5xx_not_401(
    real_db_client, rm_headers, team_world, team_headers
) -> None:
    """A real driver error reading the policy store is a 5xx, never the credential's 401."""
    await _publish_policies(real_db_client, team_world, team_headers)
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    _set(team_world, "ALTER TABLE ai_sandbox_policies RENAME TO ai_sandbox_policies_gone")
    try:
        resp = await _sync(real_db_client, credential)
    finally:
        _set(team_world, "ALTER TABLE ai_sandbox_policies_gone RENAME TO ai_sandbox_policies")
    assert resp.status_code >= 500
    assert resp.status_code != 401


async def test_sync_invalid_stored_policy_is_500_and_never_skipped(
    real_db_client, rm_headers, team_world, team_headers
) -> None:
    """A stored layer that no longer parses fails the sync; the layer is never skipped."""
    await _publish_policies(real_db_client, team_world, team_headers)
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    _corrupt_stored_document(team_world, f"org:{team_world.org['a']}", _CORRUPT_ORG_DOC)
    resp = await _sync(real_db_client, credential)
    assert resp.status_code == 500
    assert await resp.get_json() == {"error": "stored_policy_invalid"}


async def test_sync_reads_layers_per_request(
    real_db_client, rm_headers, team_world, team_headers
) -> None:
    """A policy edit after enrollment shows in the next sync, with a new ETag."""
    await _publish_policies(real_db_client, team_world, team_headers)
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    first = await _sync(real_db_client, credential)
    edited = {
        "scope_type": "org",
        "organization_id": team_world.org["a"],
        "document": {"version": 1, "resources": {"mem_mib": 1024}},
        "expected_revision": 1,
    }
    assert (await _put(real_db_client, team_headers("boss"), edited)).status_code == 200
    second = await _sync(real_db_client, credential)
    assert second.status_code == 200
    assert second.headers["ETag"] != first.headers["ETag"]
    assert (await second.get_json())["data"]["policy"]["resources"]["mem_mib"] == 1024


async def test_sync_rejects_a_revoked_machine(real_db_client, rm_headers, team_world) -> None:
    """A revoked machine gets 410 from sync like every other agent route."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    _set(team_world, "UPDATE ai_sandbox_machines SET revoked_at = :t", t=datetime.utcnow())
    assert (await _sync(real_db_client, credential)).status_code == 410
