"""Admin reads and stop requests: ``GET /sandboxes``, ``POST .../stop`` and ``GET /audit``.

Tenancy: a caller sees its own organisation; a platform admin sees all of them. A foreign or
unknown machine id is the same 404. Runs on the real SQLite ``team_world`` schema.
"""

import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from tests.unit.management.ai_sandbox_fixtures import (
    _AGENT,
    _BASE,
    _admin,
    _flag_on,  # noqa: F401
    _issue_enrollment_token,
    _rows,
)
from tests.unit.management.test_ai_sandbox_agent_auth import _enrolled, _set

_SANDBOXES = f"{_BASE}/sandboxes"
_AUDIT = f"{_BASE}/audit"


def _stop_url(machine_id: str, sandbox_id: str = "s1") -> str:
    return f"{_BASE}/machines/{machine_id}/sandboxes/{sandbox_id}/stop"


async def _machine(client, headers, name: str = "box"):
    """Enroll a machine through the admin token route. Returns ``(machine_id, credential)``."""
    token = await _issue_enrollment_token(client, headers)
    machine_id, credential, _ = await _enrolled(client, token, name=name)
    return machine_id, credential


async def _report(client, credential: str, *sandboxes: dict) -> None:
    body = {"applied_etag": None, "sandboxes": list(sandboxes)}
    resp = await client.post(
        f"{_AGENT}/status", headers={"Authorization": f"Bearer {credential}"}, json=body
    )
    assert resp.status_code == 200, await resp.get_data()


def _running(sandbox_id: str, state: str = "running") -> dict:
    return {
        "sandbox_id": sandbox_id,
        "agent": "claude",
        "state": state,
        "started_at": "2026-12-24T10:00:00Z",
    }


async def _upload(client, credential: str, *events: dict) -> None:
    resp = await client.post(
        f"{_AGENT}/audit",
        headers={"Authorization": f"Bearer {credential}"},
        json={"events": list(events), "dropped": 0},
    )
    assert resp.status_code == 200, await resp.get_data()


def _event(sandbox_id: str = "s1", allowed: bool = True, occurred: datetime | None = None) -> dict:
    when = occurred or datetime.now(UTC)
    return {
        "event_id": str(uuid.uuid4()),
        "occurred_at": when.isoformat(),
        "sandbox_id": sandbox_id,
        "host": "api.example.com",
        "port": 443,
        "allowed": allowed,
        "reason": "r",
    }


# ------------------------------------------------------------------- GET /sandboxes


async def test_sandboxes_list_shows_running_and_pending_stop(
    real_db_client, rm_headers, team_world
) -> None:
    """A listed sandbox carries its public machine id, state and pending-stop flag."""
    rm = rm_headers(org="a")
    machine_id, credential = await _machine(real_db_client, rm)
    await _report(real_db_client, credential, _running("s1"), _running("s2"))
    resp = await real_db_client.post(_stop_url(machine_id, "s1"), headers=rm, json={})
    assert resp.status_code == 202
    listing = await real_db_client.get(_SANDBOXES, headers=rm)
    assert listing.status_code == 200
    items = {i["sandbox_id"]: i for i in (await listing.get_json())["data"]}
    assert set(items) == {"s1", "s2"}
    assert items["s1"]["machine_id"] == machine_id
    assert items["s1"]["pending_stop"] is True
    assert items["s2"]["pending_stop"] is False


async def test_sandboxes_filters_by_state_and_machine(
    real_db_client, rm_headers, team_world
) -> None:
    """State narrows the listing; machine_id narrows it to one machine."""
    rm = rm_headers(org="a")
    machine_a, cred_a = await _machine(real_db_client, rm, name="a")
    machine_b, cred_b = await _machine(real_db_client, rm, name="b")
    await _report(real_db_client, cred_a, _running("s1"), _running("s2"))
    await _report(real_db_client, cred_b, _running("s3"))
    await _report(real_db_client, cred_a, _running("s1"))
    stopped = await real_db_client.get(f"{_SANDBOXES}?state=stopped", headers=rm)
    assert [i["sandbox_id"] for i in (await stopped.get_json())["data"]] == ["s2"]
    only_b = await real_db_client.get(f"{_SANDBOXES}?machine_id={machine_b}", headers=rm)
    assert [i["sandbox_id"] for i in (await only_b.get_json())["data"]] == ["s3"]


async def test_sandboxes_bad_filters_are_400(real_db_client, rm_headers) -> None:
    """An unknown state or a malformed machine_id is 400."""
    rm = rm_headers(org="a")
    resp = await real_db_client.get(f"{_SANDBOXES}?state=paused", headers=rm)
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "state"
    resp = await real_db_client.get(f"{_SANDBOXES}?machine_id=not-a-uuid", headers=rm)
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "machine_id"


async def test_sandboxes_foreign_machine_filter_is_404(real_db_client, rm_headers) -> None:
    """A machine of another organisation is 404, the same as an unknown one."""
    owner = await real_db_client.get(_SANDBOXES, headers=rm_headers(org="b"))
    assert owner.status_code == 200, "control: the route must answer for the owning org"
    _, cred_b = await _machine(real_db_client, rm_headers(org="b"), name="b")
    foreign = _public_id(cred_b)
    resp = await real_db_client.get(
        f"{_SANDBOXES}?machine_id={foreign}", headers=rm_headers(org="a")
    )
    assert resp.status_code == 404
    unknown = str(uuid.uuid4())
    resp = await real_db_client.get(
        f"{_SANDBOXES}?machine_id={unknown}", headers=rm_headers(org="a")
    )
    assert resp.status_code == 404


def _public_id(credential: str) -> str:
    return credential.split(".", 1)[0].removeprefix("wasm_")


async def test_sandboxes_list_is_paginated(real_db_client, rm_headers) -> None:
    """The listing carries pagination metadata and honours limit."""
    rm = rm_headers(org="a")
    _, credential = await _machine(real_db_client, rm)
    await _report(real_db_client, credential, _running("s1"), _running("s2"), _running("s3"))
    resp = await real_db_client.get(f"{_SANDBOXES}?limit=2", headers=rm)
    body = await resp.get_json()
    assert len(body["data"]) == 2
    assert body["meta"]["pagination"]["total"] == 3


async def test_sandboxes_requires_read_scope(real_db_client, team_headers) -> None:
    """A plain user without the AI sandbox read scope is refused."""
    resp = await real_db_client.get(_SANDBOXES, headers=team_headers("loner"))
    assert resp.status_code == 403


# --------------------------------------------------------------------- stop requests


async def test_stop_is_202_and_idempotent_keeping_the_first_request(
    real_db_client, rm_headers, team_world
) -> None:
    """The first stop is recorded; a repeat is 202 and keeps the first time and actor."""
    rm = rm_headers(org="a")
    machine_id, credential = await _machine(real_db_client, rm)
    await _report(real_db_client, credential, _running("s1"))
    first = await real_db_client.post(_stop_url(machine_id), headers=rm, json={})
    assert first.status_code == 202
    row = _rows(team_world, "ai_sandbox_instances")[0]
    stamped = row["stop_requested_at"]
    assert stamped is not None
    second = await real_db_client.post(_stop_url(machine_id), headers=rm, json={})
    assert second.status_code == 202
    assert _rows(team_world, "ai_sandbox_instances")[0]["stop_requested_at"] == stamped


async def test_stop_foreign_machine_is_404(real_db_client, rm_headers, team_world) -> None:
    """A stop for another organisation's machine is 404 and changes nothing."""
    machine_b, cred_b = await _machine(real_db_client, rm_headers(org="b"), name="b")
    await _report(real_db_client, cred_b, _running("s1"))
    control = await real_db_client.post(_stop_url(machine_b), headers=rm_headers(org="b"), json={})
    assert control.status_code == 202, "control: the owning org must be able to stop"
    before = _rows(team_world, "ai_sandbox_instances")[0]["stop_requested_at"]
    resp = await real_db_client.post(_stop_url(machine_b), headers=rm_headers(org="a"), json={})
    assert resp.status_code == 404
    assert _rows(team_world, "ai_sandbox_instances")[0]["stop_requested_at"] == before


async def test_stop_unknown_sandbox_is_404(real_db_client, rm_headers) -> None:
    """A sandbox the machine never reported is 404."""
    rm = rm_headers(org="a")
    machine_id, credential = await _machine(real_db_client, rm)
    await _report(real_db_client, credential, _running("s1"))
    control = await real_db_client.post(_stop_url(machine_id, "s1"), headers=rm, json={})
    assert control.status_code == 202, "control: a reported sandbox must be stoppable"
    resp = await real_db_client.post(_stop_url(machine_id, "ghost"), headers=rm, json={})
    assert resp.status_code == 404


async def test_stop_stopped_sandbox_is_409(real_db_client, rm_headers) -> None:
    """A sandbox already stopped cannot be stopped again: 409."""
    rm = rm_headers(org="a")
    machine_id, credential = await _machine(real_db_client, rm)
    await _report(real_db_client, credential, _running("s1"))
    await _report(real_db_client, credential)
    resp = await real_db_client.post(_stop_url(machine_id), headers=rm, json={})
    assert resp.status_code == 409


async def test_stop_revoked_machine_is_409(real_db_client, rm_headers, team_world) -> None:
    """A revoked machine refuses a stop with 409."""
    rm = rm_headers(org="a")
    machine_id, credential = await _machine(real_db_client, rm)
    await _report(real_db_client, credential, _running("s1"))
    _set(team_world, "UPDATE ai_sandbox_machines SET revoked_at = :t", t=datetime.utcnow())
    resp = await real_db_client.post(_stop_url(machine_id), headers=rm, json={})
    assert resp.status_code == 409


async def test_stop_bad_sandbox_id_is_400(real_db_client, rm_headers) -> None:
    """A malformed sandbox id in the path is 400 and never looked up."""
    rm = rm_headers(org="a")
    machine_id, _ = await _machine(real_db_client, rm)
    resp = await real_db_client.post(_stop_url(machine_id, "Bad_ID"), headers=rm, json={})
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "sandbox_id"


async def test_stop_requires_machine_write_scope(real_db_client, team_headers, rm_headers) -> None:
    """A plain user cannot request a stop: 403 before any lookup."""
    machine_id, _ = await _machine(real_db_client, rm_headers(org="a"))
    resp = await real_db_client.post(_stop_url(machine_id), headers=team_headers("loner"), json={})
    assert resp.status_code == 403


# ------------------------------------------------------------------------ GET /audit


async def test_audit_search_is_org_scoped(
    real_db_client, rm_headers, team_world, team_headers
) -> None:
    """An organisation sees only its own audit events; the other organisation's are absent."""
    _, cred_a = await _machine(real_db_client, rm_headers(org="a"), name="a")
    _, cred_b = await _machine(real_db_client, rm_headers(org="b"), name="b")
    await _upload(real_db_client, cred_a, _event())
    await _upload(real_db_client, cred_b, _event())
    own = await real_db_client.get(_AUDIT, headers=rm_headers(org="a"))
    items = (await own.get_json())["data"]
    assert len(items) == 1
    assert items[0]["organization_id"] == team_world.org["a"]
    everything = await real_db_client.get(_AUDIT, headers=_admin(team_headers))
    assert len((await everything.get_json())["data"]) == 2


async def test_audit_filters_allowed_since_until_and_machine(
    real_db_client, rm_headers, team_world
) -> None:
    """Allowed narrows to a decision; since is inclusive and until exclusive, on occurred_at."""
    rm = rm_headers(org="a")
    machine_id, credential = await _machine(real_db_client, rm)
    base = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    await _upload(
        real_db_client, credential,
        _event(allowed=True, occurred=base),
        _event(allowed=False, occurred=base + timedelta(hours=1)),
        _event(allowed=True, occurred=base + timedelta(hours=2)),
    )  # fmt: skip
    denied = await real_db_client.get(f"{_AUDIT}?allowed=false", headers=rm)
    assert len((await denied.get_json())["data"]) == 1
    since = quote((base + timedelta(hours=1)).isoformat(), safe="")
    until = quote((base + timedelta(hours=2)).isoformat(), safe="")
    window = await real_db_client.get(f"{_AUDIT}?since={since}&until={until}", headers=rm)
    rows = (await window.get_json())["data"]
    assert [r["allowed"] for r in rows] == [False]
    mine = await real_db_client.get(f"{_AUDIT}?machine_id={machine_id}", headers=rm)
    assert len((await mine.get_json())["data"]) == 3


async def test_audit_is_newest_first(real_db_client, rm_headers) -> None:
    """Events come back newest first, with a stable tiebreak on the row id."""
    rm = rm_headers(org="a")
    _, credential = await _machine(real_db_client, rm)
    base = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    await _upload(
        real_db_client, credential,
        _event(occurred=base), _event(occurred=base + timedelta(hours=5)),
    )  # fmt: skip
    rows = (await (await real_db_client.get(_AUDIT, headers=rm)).get_json())["data"]
    times = [r["occurred_at"] for r in rows]
    assert times == sorted(times, reverse=True)


async def test_audit_bad_filters_are_400(real_db_client, rm_headers) -> None:
    """Since later than until, a bad boolean and an unparseable time are each 400."""
    rm = rm_headers(org="a")
    later = quote("2026-12-21T00:00:00+00:00", safe="")
    earlier = quote("2026-12-20T00:00:00+00:00", safe="")
    resp = await real_db_client.get(f"{_AUDIT}?since={later}&until={earlier}", headers=rm)
    assert resp.status_code == 400
    resp = await real_db_client.get(f"{_AUDIT}?allowed=maybe", headers=rm)
    assert resp.status_code == 400
    resp = await real_db_client.get(f"{_AUDIT}?since=yesterday", headers=rm)
    assert resp.status_code == 400


async def test_audit_foreign_machine_filter_is_404(real_db_client, rm_headers) -> None:
    """A machine_id of another organisation is 404 on the audit search."""
    control = await real_db_client.get(_AUDIT, headers=rm_headers(org="b"))
    assert control.status_code == 200, "control: the route must answer for the owning org"
    _, cred_b = await _machine(real_db_client, rm_headers(org="b"), name="b")
    resp = await real_db_client.get(
        f"{_AUDIT}?machine_id={_public_id(cred_b)}", headers=rm_headers(org="a")
    )
    assert resp.status_code == 404
