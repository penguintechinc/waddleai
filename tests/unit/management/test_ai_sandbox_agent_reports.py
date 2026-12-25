"""Machine status reports and audit uploads: ``POST /agent/status`` and ``POST /agent/audit``."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from services.management.app import audit
from services.management.app.api.v1 import ai_sandbox_agent as agent
from services.management.app.api.v1 import ai_sandbox_agent_reports as reports
from tests.unit.management.ai_sandbox_agent_helpers import (
    _AUDIT,
    _STATUS,
    _audit_body,
    _bearer,
    _event,
    _instances,
    _machine_for,
    _post,
    _sandbox,
    _status,
    _sync,
)
from tests.unit.management.ai_sandbox_fixtures import (
    _BASE,
    _flag_on,  # noqa: F401 -- autouse flag fixture, applies only when imported
    _rows,
)
from tests.unit.management.test_ai_sandbox_agent_auth import _set

# ------------------------------------------------------------------------- status


async def test_status_marks_missing_sandboxes_stopped(
    real_db_client, rm_headers, team_world
) -> None:
    """Rows the report leaves out become stopped and drop out of the pending stop list."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    resp = await _post(
        real_db_client, _STATUS, credential,
        _status(None, _sandbox("s1"), _sandbox("s2")),
    )  # fmt: skip
    assert resp.status_code == 200
    resp = await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1")))
    assert resp.status_code == 200
    rows = _instances(team_world, machine_id)
    assert rows["s1"]["state"] == "running"
    assert rows["s2"]["state"] == "stopped"


async def test_status_only_touches_own_machine(real_db_client, rm_headers, team_world) -> None:
    """A report from machine B never changes machine A's sandboxes, even with the same id."""
    rm = rm_headers(org="a")
    machine_a, cred_a = await _machine_for(real_db_client, rm, name="a")
    machine_b, cred_b = await _machine_for(real_db_client, rm, name="b")
    await _post(real_db_client, _STATUS, cred_a, _status(None, _sandbox("s1")))
    await _post(real_db_client, _STATUS, cred_b, _status(None, _sandbox("s1")))
    await _post(real_db_client, _STATUS, cred_a, _status(None, _sandbox("s2")))
    assert _instances(team_world, machine_a)["s1"]["state"] == "stopped"
    assert _instances(team_world, machine_b)["s1"]["state"] == "running"


async def test_status_stores_applied_etag_and_clears_last_error(
    real_db_client, rm_headers, team_world
) -> None:
    """applied_etag is stored; last_error is set, then cleared when a later report omits it."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    await _post(real_db_client, _STATUS, credential, _status("a" * 64, last_error="boom"))
    row = next(r for r in _rows(team_world, "ai_sandbox_machines") if r["public_id"] == machine_id)
    assert row["applied_etag"] == "a" * 64
    assert row["last_error"] == "boom"
    await _post(real_db_client, _STATUS, credential, _status("b" * 64))
    row = next(r for r in _rows(team_world, "ai_sandbox_machines") if r["public_id"] == machine_id)
    assert row["last_error"] is None


async def test_status_truncates_last_error_to_500(real_db_client, rm_headers, team_world) -> None:
    """An over-long error report is kept, cut to 500 characters, never refused."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    resp = await _post(real_db_client, _STATUS, credential, _status(None, last_error="e" * 900))
    assert resp.status_code == 200
    row = next(r for r in _rows(team_world, "ai_sandbox_machines") if r["public_id"] == machine_id)
    assert row["last_error"] == "e" * 500


async def test_status_stop_kept_while_running_and_cleared_when_stopped(
    real_db_client, rm_headers, team_world
) -> None:
    """A running report keeps a pending stop; a stopped report clears it."""
    rm = rm_headers(org="a")
    machine_id, credential = await _machine_for(real_db_client, rm)
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1")))
    await real_db_client.post(
        f"{_BASE}/machines/{machine_id}/sandboxes/s1/stop", headers=rm, json={}
    )
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1")))
    assert _instances(team_world, machine_id)["s1"]["stop_requested_at"] is not None
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1", "stopped")))
    row = _instances(team_world, machine_id)["s1"]
    assert row["state"] == "stopped"
    assert row["stop_requested_at"] is None


async def test_status_running_again_after_stopped_has_no_pending_stop(
    real_db_client, rm_headers, team_world
) -> None:
    """A sandbox that reappears running after it stopped is running with no stop pending."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1")))
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1", "stopped")))
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1")))
    row = _instances(team_world, machine_id)["s1"]
    assert row["state"] == "running"
    assert row["stop_requested_at"] is None


async def test_status_prunes_stopped_rows_past_retention(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A stopped row older than the audit retention is deleted, so the table stays bounded."""
    monkeypatch.setenv("AI_SANDBOX_AUDIT_RETENTION_DAYS", "7")
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    await _post(
        real_db_client, _STATUS, credential, _status(None, _sandbox("old"), _sandbox("new"))
    )
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("new")))
    _set(
        team_world,
        "UPDATE ai_sandbox_instances SET updated_at = :t WHERE sandbox_id = 'old'",
        t=datetime.utcnow() - timedelta(days=8),
    )
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("new")))
    assert "old" not in _instances(team_world, machine_id)
    assert _instances(team_world, machine_id)["new"]["state"] == "running"


@pytest.mark.parametrize(
    ("body", "field"),
    [
        pytest.param(
            _status(None, _sandbox("s1"), _sandbox("s1")),
            "sandboxes[1].sandbox_id",
            id="duplicate-id",
        ),
        pytest.param(_status(None, _sandbox("Bad")), "sandboxes[0].sandbox_id", id="uppercase-id"),
        pytest.param(
            _status(None, _sandbox("s1", state="paused")), "sandboxes[0].state", id="unknown-state"
        ),
        pytest.param(
            _status(None, {**_sandbox("s1"), "started_at": "2026-12-24T10:00:00"}),
            "sandboxes[0].started_at",
            id="naive-timestamp",
        ),
        pytest.param(
            _status(None, {**_sandbox("s1"), "started_at": "2030-01-01T00:00:00Z"}),
            "sandboxes[0].started_at",
            id="future-timestamp",
        ),
        pytest.param(
            _status(None, {**_sandbox("s1"), "agent": "x" * 256}),
            "sandboxes[0].agent",
            id="agent-too-long",
        ),
        pytest.param(_status("x" * 256), "applied_etag", id="etag-too-long"),
        pytest.param({"applied_etag": None}, "sandboxes", id="missing-list"),
    ],
)
async def test_status_bad_body_is_400_naming_the_field(
    real_db_client, rm_headers, team_world, body, field
) -> None:
    """A bad report is 400 with the field and index named, and nothing is stored."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    resp = await _post(real_db_client, _STATUS, credential, body)
    assert resp.status_code == 400
    data = await resp.get_json()
    assert data["field"] == field
    assert "x" * 20 not in repr(data)
    assert _instances(team_world, machine_id) == {}


async def test_status_over_200_sandboxes_is_413(real_db_client, rm_headers) -> None:
    """More than 200 sandboxes is 413, judged before the list is validated."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    sandboxes = [_sandbox(f"s{i}") for i in range(201)]
    resp = await _post(real_db_client, _STATUS, credential, _status(None, *sandboxes))
    assert resp.status_code == 413


async def test_status_oversized_body_is_413_before_parsing(real_db_client, rm_headers) -> None:
    """A body over the byte cap is 413 without being parsed."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    resp = await real_db_client.post(
        _STATUS,
        headers={**_bearer(credential), "Content-Type": "application/json"},
        data="{" + '"x": "' + "a" * (reports.MAX_REPORT_BODY_BYTES + 10) + '"}',
    )
    assert resp.status_code == 413


# -------------------------------------------------------------------------- audit


async def test_audit_batch_retry_is_deduplicated(real_db_client, rm_headers) -> None:
    """The same batch sent twice: the second answer is accepted 0, duplicates equal to the count."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    batch = _audit_body(_event(), _event(), dropped=0)
    first = await _post(real_db_client, _AUDIT, credential, batch)
    assert first.status_code == 200
    assert (await first.get_json())["data"] == {"accepted": 2, "duplicates": 0}
    second = await _post(real_db_client, _AUDIT, credential, batch)
    assert (await second.get_json())["data"] == {"accepted": 0, "duplicates": 2}


async def test_audit_duplicates_within_one_batch_count_once(
    real_db_client, rm_headers, team_world
) -> None:
    """Two copies of one event in one batch store one row and count one duplicate."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    event = _event()
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(event, dict(event)))
    assert (await resp.get_json())["data"] == {"accepted": 1, "duplicates": 1}
    assert len([r for r in _rows(team_world, "ai_sandbox_audit_events")]) == 1


async def test_same_event_id_from_two_machines_both_stored(
    real_db_client, rm_headers, team_world
) -> None:
    """Event ids are unique per machine, so two machines may both report the same id."""
    rm = rm_headers(org="a")
    _, cred_a = await _machine_for(real_db_client, rm, name="a")
    _, cred_b = await _machine_for(real_db_client, rm, name="b")
    event = _event()
    first = await _post(real_db_client, _AUDIT, cred_a, _audit_body(event))
    second = await _post(real_db_client, _AUDIT, cred_b, _audit_body(event))
    assert (await first.get_json())["data"]["accepted"] == 1
    assert (await second.get_json())["data"]["accepted"] == 1
    assert len(_rows(team_world, "ai_sandbox_audit_events")) == 2


async def test_audit_over_500_is_413(real_db_client, rm_headers) -> None:
    """More than 500 events is 413."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    events = [_event() for _ in range(501)]
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(*events))
    assert resp.status_code == 413


async def test_audit_event_time_is_bounded(real_db_client, rm_headers, team_world) -> None:
    """An event more than 24 hours ahead is 400; one 23 hours ahead is accepted."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    far = (datetime.now(UTC) + timedelta(hours=25)).isoformat()
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(_event(occurred_at=far)))
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "events[0].occurred_at"
    near = (datetime.now(UTC) + timedelta(hours=23)).isoformat()
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(_event(occurred_at=near)))
    assert resp.status_code == 200


async def test_audit_one_bad_event_rejects_the_whole_batch(
    real_db_client, rm_headers, team_world
) -> None:
    """Any single bad event gives 400 naming its index, and stores none of the batch."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    good = _event()
    bad = _event(port=0)
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(good, bad))
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "events[1].port"
    assert _rows(team_world, "ai_sandbox_audit_events") == []


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        pytest.param({"event_id": "NOT-A-UUID"}, "events[0].event_id", id="not-uuid"),
        pytest.param({"event_id": str(uuid.uuid4()).upper()}, "events[0].event_id", id="uppercase"),
        pytest.param({"port": True}, "events[0].port", id="bool-port"),
        pytest.param({"port": 65536}, "events[0].port", id="port-high"),
        pytest.param({"allowed": "yes"}, "events[0].allowed", id="allowed-not-bool"),
        pytest.param({"reason": "r" * 501}, "events[0].reason", id="reason-too-long"),
        pytest.param({"host": "h" * 254}, "events[0].host", id="host-too-long"),
        pytest.param({"binary_path": "/" + "b" * 1024}, "events[0].binary_path", id="path-long"),
        pytest.param({"matched_rule": "m" * 256}, "events[0].matched_rule", id="rule-long"),
        pytest.param({"sandbox_id": "../x"}, "events[0].sandbox_id", id="bad-sandbox"),
        pytest.param({"occurred_at": "2026-12-24T10:00:00"}, "events[0].occurred_at", id="naive"),
        pytest.param({"reason": "bad\x00char"}, "events[0].reason", id="control-char"),
    ],
)
async def test_audit_bad_event_field_is_400(real_db_client, rm_headers, overrides, field) -> None:
    """Each malformed event field is 400, names its index, and never echoes the value."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(_event(**overrides)))
    assert resp.status_code == 400
    data = await resp.get_json()
    assert data["field"] == field
    assert "NOT-A-UUID" not in repr(data)


async def test_audit_dropped_is_counted_and_logged(real_db_client, rm_headers, caplog) -> None:
    """A non-zero dropped count is logged as a warning and added to the Prometheus counter."""
    from prometheus_client import REGISTRY

    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    before = REGISTRY.get_sample_value("waddleai_ai_sandbox_audit_dropped_total") or 0.0
    with caplog.at_level("WARNING"):
        resp = await _post(real_db_client, _AUDIT, credential, _audit_body(dropped=7))
    assert resp.status_code == 200
    after = REGISTRY.get_sample_value("waddleai_ai_sandbox_audit_dropped_total")
    assert after - before == 7
    assert any("dropped" in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)


@pytest.mark.parametrize("dropped", [-1, 2**31, "3", 1.5, None])
async def test_audit_dropped_must_be_a_bounded_integer(real_db_client, rm_headers, dropped) -> None:
    """Dropped is a non-negative integer below the signed 32-bit bound."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    resp = await _post(real_db_client, _AUDIT, credential, {"events": [], "dropped": dropped})
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "dropped"


async def test_audit_retention_deletes_old_events(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """Upload removes this machine's events received before the retention window."""
    monkeypatch.setenv("AI_SANDBOX_AUDIT_RETENTION_DAYS", "3")
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    await _post(real_db_client, _AUDIT, credential, _audit_body(_event()))
    _set(team_world, "UPDATE ai_sandbox_audit_events SET received_at = :t",
         t=datetime.utcnow() - timedelta(days=4))  # fmt: skip
    await _post(real_db_client, _AUDIT, credential, _audit_body(_event()))
    rows = _rows(team_world, "ai_sandbox_audit_events")
    assert len(rows) == 1
    assert rows[0]["received_at"] > datetime.utcnow() - timedelta(days=1)


@pytest.mark.parametrize("raw", ["abc", "0", "-4"])
def test_retention_falls_back_to_30_days(monkeypatch, caplog, raw) -> None:
    """An invalid or non-positive retention setting is 30 days, with a warning."""
    monkeypatch.setenv("AI_SANDBOX_AUDIT_RETENTION_DAYS", raw)
    with caplog.at_level("WARNING"):
        assert reports.audit_retention_days() == 30
    assert any("AI_SANDBOX_AUDIT_RETENTION_DAYS" in r.getMessage() for r in caplog.records)


async def test_audit_retry_after_a_unique_conflict_gives_correct_counts(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A concurrent writer stores one event between our read and our insert: retry, no error.

    The race is made deterministic: after the first read, another connection commits the same
    event. Our insert then meets the real SQLite unique constraint, and the retry sees the row.
    """
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    event = _event()
    real_read = reports._existing_event_ids
    raced = {"done": False}

    def read_then_race(database, machine_db_id, event_ids):
        found = real_read(database, machine_db_id, event_ids)
        if not raced["done"]:
            raced["done"] = True
            _set(
                team_world,
                "INSERT INTO ai_sandbox_audit_events (machine_id, organization_id, event_id, "
                "occurred_at, sandbox_id, host, port, binary_path, allowed, matched_rule, reason, "
                "received_at) SELECT id, organization_id, :e, :t, 's1', 'h', 1, NULL, 1, NULL, "
                "'r', :t FROM ai_sandbox_machines WHERE public_id = :p",
                e=event["event_id"], t=datetime.utcnow(), p=_public_id_of(team_world, credential),
            )  # fmt: skip
        return found

    monkeypatch.setattr(reports, "_existing_event_ids", read_then_race)
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(event))
    assert resp.status_code == 200
    assert (await resp.get_json())["data"] == {"accepted": 0, "duplicates": 1}
    assert len(_rows(team_world, "ai_sandbox_audit_events")) == 1


def _public_id_of(w, credential: str) -> str:
    return credential.split(".", 1)[0].removeprefix("wasm_")


async def test_audit_ignores_organisation_and_machine_in_the_body(
    real_db_client, rm_headers, team_world
) -> None:
    """Tenancy comes from the credential; body fields naming another machine or org are ignored."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    body = {**_audit_body(_event()), "machine_id": "someone-else", "organization_id": 999}
    resp = await _post(real_db_client, _AUDIT, credential, body)
    assert resp.status_code == 200
    row = _rows(team_world, "ai_sandbox_audit_events")[0]
    assert row["organization_id"] == team_world.org["a"]
    assert row["machine_id"] == _machine_pk(team_world, machine_id)


def _machine_pk(w, public_id: str) -> int:
    return next(r for r in _rows(w, "ai_sandbox_machines") if r["public_id"] == public_id)["id"]


async def test_audit_database_error_is_5xx_not_401(real_db_client, rm_headers, team_world) -> None:
    """A real driver error storing audit events is a 5xx, never a 401."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    _set(team_world, "ALTER TABLE ai_sandbox_audit_events RENAME TO ai_sandbox_audit_gone")
    try:
        resp = await _post(real_db_client, _AUDIT, credential, _audit_body(_event()))
    finally:
        _set(team_world, "ALTER TABLE ai_sandbox_audit_gone RENAME TO ai_sandbox_audit_events")
    assert resp.status_code >= 500
    assert resp.status_code != 401


# ------------------------------------------------------------------ admin audit rows


async def test_agent_polling_writes_no_admin_audit_rows(
    real_db_client, rm_headers, monkeypatch
) -> None:
    """Sync, status and audit upload write no admin audit row, however often a machine polls."""
    records: list[audit.AuditRecord] = []
    monkeypatch.setattr(audit, "_write_audit_row", records.append)
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    records.clear()
    await _sync(real_db_client, credential)
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1")))
    await _post(real_db_client, _AUDIT, credential, _audit_body(_event()))
    assert records == []


def test_module_constants_are_the_contract() -> None:
    """The contract numbers are fixed here so a change to them is a deliberate test edit."""
    assert reports.MAX_SANDBOXES == 200
    assert reports.MAX_EVENTS == 500
    assert agent.CREDENTIAL_LIFETIME == timedelta(days=90)
