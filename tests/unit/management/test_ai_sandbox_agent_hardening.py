"""Review hardening of the machine routes: dotted ids, no-500 inputs, free-text cleaning, pruning.

Each test here was written first and watched to fail. They cover the fix round 1 items: a dot in a
sandbox id, timestamps and bodies that used to answer 500, the 413 body shape, audit free-text
cleaning, the retried-batch drop count, the recorded stop requester, and stale stop fields.
"""

from datetime import datetime, timedelta
from urllib.parse import quote

import pytest
from prometheus_client import REGISTRY

from services.management.app.api.v1 import ai_sandbox_agent_reports as reports
from services.management.app.api.v1 import ai_sandbox_agent_validate as validate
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
from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401
    _BASE,
    _flag_on,
    _rows,
)
from tests.unit.management.test_ai_sandbox_agent_auth import _set

_DROPPED = "waddleai_ai_sandbox_audit_dropped_total"


def _machine_row(w, public_id: str) -> dict:
    return next(r for r in _rows(w, "ai_sandbox_machines") if r["public_id"] == public_id)


def _dropped_total() -> float:
    return REGISTRY.get_sample_value(_DROPPED) or 0.0


async def _stored_events(client, rm) -> list[dict]:
    resp = await client.get(f"{_BASE}/audit", headers=rm)
    assert resp.status_code == 200, await resp.get_data()
    return (await resp.get_json())["data"]


# ------------------------------------------------------------------ dotted sandbox ids


async def test_dotted_sandbox_id_works_on_status_audit_sync_and_stop(
    real_db_client, rm_headers, team_world
) -> None:
    """A dot is a legal sandbox id character, so the whole machine loop accepts ``svc.v1``."""
    rm = rm_headers(org="a")
    machine_id, credential = await _machine_for(real_db_client, rm)
    dotted = "svc.v1"
    resp = await _post(real_db_client, _STATUS, credential, _status(None, _sandbox(dotted)))
    assert resp.status_code == 200
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(_event(dotted)))
    assert resp.status_code == 200
    assert (await resp.get_json())["data"]["accepted"] == 1
    stop = await real_db_client.post(
        f"{_BASE}/machines/{machine_id}/sandboxes/{dotted}/stop", headers=rm, json={}
    )
    assert stop.status_code == 202
    body = await (await _sync(real_db_client, credential)).get_json()
    assert body["data"]["stop_sandbox_ids"] == [dotted]


# ----------------------------------------------------------- inputs that used to be 500


async def test_lone_surrogate_in_last_error_is_cleaned_not_a_server_error(
    real_db_client, rm_headers, team_world
) -> None:
    r"""A JSON \ud800 escape becomes '?' in the stored error. The request still succeeds."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    resp = await _post(
        real_db_client, _STATUS, credential, _status(None, last_error="boom \ud800 end")
    )
    assert resp.status_code == 200
    assert _machine_row(team_world, machine_id)["last_error"] == "boom ? end"


@pytest.mark.parametrize("stamp", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"])
async def test_timestamp_that_overflows_utc_is_400_on_every_time_input(
    real_db_client, rm_headers, stamp
) -> None:
    """A time whose UTC form falls outside the datetime range is a 400 naming the field."""
    rm = rm_headers(org="a")
    _, credential = await _machine_for(real_db_client, rm)
    resp = await _post(
        real_db_client, _STATUS, credential, _status(None, {**_sandbox("s1"), "started_at": stamp})
    )
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "sandboxes[0].started_at"
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(_event(occurred_at=stamp)))
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "events[0].occurred_at"
    resp = await real_db_client.get(f"{_BASE}/audit?since={quote(stamp)}", headers=rm)
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "since"
    resp = await real_db_client.get(f"{_BASE}/audit?until={quote(stamp)}", headers=rm)
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "until"


async def test_deeply_nested_json_is_400_not_a_server_error(real_db_client, rm_headers) -> None:
    """Nesting past the parser's recursion limit is refused as a bad body on both routes."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    raw = "[" * 100_000 + "]" * 100_000
    for path in (_STATUS, _AUDIT):
        resp = await real_db_client.post(
            path,
            headers={**_bearer(credential), "Content-Type": "application/json"},
            data=raw,
        )
        assert resp.status_code == 400, path
        assert (await resp.get_json())["field"] == "body"


@pytest.mark.parametrize(
    ("raw", "expected", "warns"),
    [
        ("3650", 3650, False),
        ("3651", 3650, True),
        ("999999999", 3650, True),
        ("999999999999999999999999", 3650, True),
        ("10", 10, False),
        ("abc", 30, True),
        ("0", 30, True),
        ("-4", 30, True),
    ],
)
def test_retention_is_clamped_above_3650_and_reset_when_invalid(
    monkeypatch, caplog, raw, expected, warns
) -> None:
    """Above 3650 days clamps to 3650 with a warning. Unparseable or non-positive is 30 days."""
    monkeypatch.setenv("AI_SANDBOX_AUDIT_RETENTION_DAYS", raw)
    with caplog.at_level("WARNING"):
        assert reports.audit_retention_days() == expected
    assert any("AI_SANDBOX_AUDIT_RETENTION_DAYS" in r.getMessage() for r in caplog.records) == warns


async def test_huge_retention_setting_does_not_break_a_report(
    real_db_client, rm_headers, monkeypatch
) -> None:
    """A retention value far beyond the date range still lets status and audit succeed."""
    monkeypatch.setenv("AI_SANDBOX_AUDIT_RETENTION_DAYS", "999999999")
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    resp = await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1")))
    assert resp.status_code == 200
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(_event()))
    assert resp.status_code == 200


# ------------------------------------------------------------------- body cap and 413


async def test_oversized_report_is_413_json_that_names_the_limit(
    real_db_client, rm_headers
) -> None:
    """Over the app's body limit is 413 with the limit in the body, so the agent can split."""
    limit = real_db_client.app.config["MAX_CONTENT_LENGTH"]
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    raw = '{"events": ["' + "a" * limit + '"], "dropped": 0}'
    resp = await real_db_client.post(
        _AUDIT,
        headers={**_bearer(credential), "Content-Type": "application/json"},
        data=raw,
    )
    assert resp.status_code == 413
    body = await resp.get_json()
    assert body["max_bytes"] == limit
    assert isinstance(body["error"], str) and body["error"]


async def test_500_events_with_maximum_length_fields_are_accepted(
    real_db_client, rm_headers
) -> None:
    """A full contract batch fits the body cap even when every free-text field is at its limit."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    events = [
        _event(
            sandbox_id="s" * 128,
            host="h" * 253,
            binary_path="/" + "b" * 1023,
            matched_rule="m" * 255,
            reason="r" * 500,
        )
        for _ in range(validate.MAX_EVENTS)
    ]
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(*events))
    assert resp.status_code == 200
    assert (await resp.get_json())["data"] == {"accepted": 500, "duplicates": 0}


# ------------------------------------------------------- audit free-text suppression


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"host": "a\x00b\ud800c"}, {"host": "a?b?c"}),
        ({"host": ""}, {"host": None}),
        ({"host": None}, {"host": None}),
        ({"reason": ""}, {"reason": None}),
        ({"reason": "\x1b[31mred"}, {"reason": "?[31mred"}),
        ({"binary_path": "x" * 2000}, {"binary_path": "x" * 1023 + "…"}),
        ({"matched_rule": "m" * 300}, {"matched_rule": "m" * 254 + "…"}),
        ({"reason": "r" * 500}, {"reason": "r" * 500}),
    ],
)
async def test_free_text_is_cleaned_and_the_batch_is_kept(
    real_db_client, rm_headers, overrides, expected
) -> None:
    """Odd free text from the sandboxed process never rejects a batch. It is cleaned or cut."""
    rm = rm_headers(org="a")
    _, credential = await _machine_for(real_db_client, rm)
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(_event(**overrides)))
    assert resp.status_code == 200, await resp.get_data()
    stored = (await _stored_events(real_db_client, rm))[0]
    for key, value in expected.items():
        assert stored[key] == value, key


@pytest.mark.parametrize("missing", ["host", "port", "reason"])
async def test_required_free_text_keys_must_be_present(real_db_client, rm_headers, missing) -> None:
    """host, port and reason must be present in each event, even when their value is null."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    event = _event()
    del event[missing]
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(event))
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == f"events[0].{missing}"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("host", 5),
        ("reason", True),
        ("matched_rule", ["x"]),
        ("binary_path", 7),
        ("port", None),
        ("port", 0),
        ("port", 65536),
        ("port", "443"),
        ("port", True),
    ],
)
async def test_wrong_json_type_or_port_range_is_still_400(
    real_db_client, rm_headers, key, value
) -> None:
    """A wrong JSON type is still refused, and port must be an integer from 1 to 65535."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    resp = await _post(real_db_client, _AUDIT, credential, _audit_body(_event(**{key: value})))
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == f"events[0].{key}"


# ------------------------------------------------------------- dropped and retries


async def test_dropped_is_not_counted_again_when_a_stored_batch_is_retried(
    real_db_client, rm_headers
) -> None:
    """A retry of a batch with nothing newly accepted adds no dropped count. An empty batch does."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    batch = _audit_body(_event(), dropped=4)
    before = _dropped_total()
    assert (await _post(real_db_client, _AUDIT, credential, batch)).status_code == 200
    counted = _dropped_total()
    assert counted - before == 4
    assert (await _post(real_db_client, _AUDIT, credential, batch)).status_code == 200
    assert _dropped_total() == counted
    assert (
        await _post(real_db_client, _AUDIT, credential, _audit_body(dropped=2))
    ).status_code == 200
    assert _dropped_total() == counted + 2


# ------------------------------------------------------------- pruning and stop state


async def test_audit_prune_leaves_another_machines_old_events_alone(
    real_db_client, rm_headers, team_world
) -> None:
    """Pruning removes only the uploading machine's old events, never another machine's."""
    rm = rm_headers(org="a")
    machine_a, cred_a = await _machine_for(real_db_client, rm, name="a")
    machine_b, cred_b = await _machine_for(real_db_client, rm, name="b")
    await _post(real_db_client, _AUDIT, cred_b, _audit_body(_event()))
    await _post(real_db_client, _AUDIT, cred_a, _audit_body(_event()))
    _set(
        team_world,
        "UPDATE ai_sandbox_audit_events SET received_at = :t",
        t=datetime.utcnow() - timedelta(days=40),
    )
    await _post(real_db_client, _AUDIT, cred_a, _audit_body(_event()))
    rows = _rows(team_world, "ai_sandbox_audit_events")
    owner_b = _machine_row(team_world, machine_b)["id"]
    owner_a = _machine_row(team_world, machine_a)["id"]
    assert sorted(r["machine_id"] for r in rows) == sorted([owner_b, owner_a])
    old_b = [r for r in rows if r["machine_id"] == owner_b]
    assert old_b[0]["received_at"] < datetime.utcnow() - timedelta(days=30)


async def test_stop_records_the_first_requester_and_keeps_it(
    real_db_client, rm_headers, team_world
) -> None:
    """The stop stores who asked. A repeat by someone else keeps the first requester."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1")))
    url = f"{_BASE}/machines/{machine_id}/sandboxes/s1/stop"
    first = await real_db_client.post(url, headers=rm_headers(user="mia", org="a"), json={})
    assert first.status_code == 202
    assert _instances(team_world, machine_id)["s1"]["stop_requested_by"] == team_world.u["mia"]
    second = await real_db_client.post(url, headers=rm_headers(user="boss", org="a"), json={})
    assert second.status_code == 202
    assert _instances(team_world, machine_id)["s1"]["stop_requested_by"] == team_world.u["mia"]


async def test_sync_lists_only_running_sandboxes_in_the_stop_list(
    real_db_client, rm_headers, team_world
) -> None:
    """A stopped sandbox with a leftover stop stamp is not sent to the machine as a stop."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1"), _sandbox("s2")))
    stamp = datetime.utcnow()
    _set(team_world, "UPDATE ai_sandbox_instances SET stop_requested_at = :t", t=stamp)
    _set(team_world, "UPDATE ai_sandbox_instances SET state = 'stopped' WHERE sandbox_id = 's2'")
    body = await (await _sync(real_db_client, credential)).get_json()
    assert body["data"]["stop_sandbox_ids"] == ["s1"]


async def test_status_running_over_a_stored_stopped_row_clears_the_stale_stop(
    real_db_client, rm_headers, team_world
) -> None:
    """A row stored as stopped, with stop fields, that reports running again loses those fields."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1")))
    _set(
        team_world,
        "UPDATE ai_sandbox_instances SET state = 'stopped', stop_requested_at = :t, "
        "stop_requested_by = 7",
        t=datetime.utcnow(),
    )
    resp = await _post(real_db_client, _STATUS, credential, _status(None, _sandbox("s1")))
    assert resp.status_code == 200
    row = _instances(team_world, machine_id)["s1"]
    assert row["state"] == "running"
    assert row["stop_requested_at"] is None
    assert row["stop_requested_by"] is None
