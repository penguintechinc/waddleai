"""Error paths of the machine report routes, and the ``allowed=true`` audit filter."""

# ruff: noqa: F811 -- fixture parameters shadow the imported fixture names, as in other tests
from unittest.mock import patch

from sqlalchemy.exc import OperationalError

from services.management.app.api.v1 import ai_sandbox_agent_reports as reports
from tests.unit.management.ai_sandbox_agent_helpers import (
    _AUDIT,
    _STATUS,
    _audit_body,
    _bearer,
    _event,
    _machine_for,
    _post,
    _status,
)
from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401 -- registers fixtures
    _BASE,
    _flag_on,
    rm_headers,
)


async def test_report_body_must_be_a_json_object(real_db_client, rm_headers) -> None:
    """Unparseable JSON and a non-object JSON body are both 400 on the body field."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    for path in (_STATUS, _AUDIT):
        headers = {**_bearer(credential), "Content-Type": "application/json"}
        resp = await real_db_client.post(path, headers=headers, data=b"not json")
        assert resp.status_code == 400
        assert await resp.get_json() == {"error": "Invalid request field", "field": "body"}
        resp = await _post(real_db_client, path, credential, ["not", "an", "object"])
        assert resp.status_code == 400


async def test_status_database_error_is_a_server_error(real_db_client, rm_headers) -> None:
    """A database failure while storing a report is a 5xx, never a credential refusal."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    failure = OperationalError("UPDATE", {}, Exception("database is down"))
    with patch.object(reports, "_apply_status", side_effect=failure):
        resp = await _post(real_db_client, _STATUS, credential, _status(None))
    assert resp.status_code >= 500
    assert resp.status_code not in (401, 410)


async def test_audit_database_error_is_a_server_error(real_db_client, rm_headers) -> None:
    """A database failure while storing audit events is a 5xx and writes nothing."""
    _, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    failure = OperationalError("INSERT", {}, Exception("database is down"))
    with patch.object(reports, "_store_events", side_effect=failure):
        resp = await _post(real_db_client, _AUDIT, credential, _audit_body(_event()))
    assert resp.status_code >= 500


async def test_audit_search_allowed_true_returns_only_allowed_events(
    real_db_client, rm_headers
) -> None:
    """``allowed=true`` keeps the allowed events and drops the denied ones."""
    machine_id, credential = await _machine_for(real_db_client, rm_headers(org="a"))
    allowed = _event("s1", allowed=True)
    denied = _event("s2", allowed=False)
    upload = await _post(real_db_client, _AUDIT, credential, _audit_body(allowed, denied))
    assert upload.status_code == 200

    resp = await real_db_client.get(
        f"{_BASE}/audit?machine_id={machine_id}&allowed=true", headers=rm_headers(org="a")
    )
    assert resp.status_code == 200
    rows = (await resp.get_json())["data"]
    assert [row["event_id"] for row in rows] == [allowed["event_id"]]
