"""Shared helpers for the machine-facing agent tests (sync, status and audit upload)."""

import uuid
from datetime import UTC, datetime

from services.management.app.api.v1 import ai_sandbox_agent_reports as reports  # noqa: F401
from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401
    _AGENT,
    _BASE,
    _CORRUPT_ORG_DOC,
    _GLOBAL_DOC,
    _ORG_DOC,
    _TEAM_DOC,
    _corrupt_stored_document,
    _enroll,
    _flag_on,
    _issue_enrollment_token,
    _put,
    _rotate,
    _rows,
)
from tests.unit.management.test_ai_sandbox_agent_auth import _enrolled

_SYNC = f"{_AGENT}/sync"
_STATUS = f"{_AGENT}/status"
_AUDIT = f"{_AGENT}/audit"
_ETAG_RE = r'^"[0-9a-f]{64}"$'


def _bearer(credential: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {credential}"}


async def _sync(client, credential: str, if_none_match: str | None = None):
    headers = _bearer(credential)
    if if_none_match is not None:
        headers["If-None-Match"] = if_none_match
    return await client.get(_SYNC, headers=headers)


async def _post(client, path: str, credential: str, body):
    return await client.post(path, headers=_bearer(credential), json=body)


def _sandbox(sandbox_id: str, state: str = "running", agent_name: str = "claude") -> dict:
    return {
        "sandbox_id": sandbox_id,
        "agent": agent_name,
        "state": state,
        "started_at": "2026-12-24T10:00:00Z",
    }


def _status(applied_etag: str | None, *sandboxes: dict, last_error=None) -> dict:
    body = {"applied_etag": applied_etag, "sandboxes": list(sandboxes)}
    if last_error is not None:
        body["last_error"] = last_error
    return body


def _event(sandbox_id: str = "s1", event_id: str | None = None, **overrides) -> dict:
    event = {
        "event_id": event_id or str(uuid.uuid4()),
        "occurred_at": datetime.now(UTC).isoformat(),
        "sandbox_id": sandbox_id,
        "host": "api.example.com",
        "port": 443,
        "binary_path": "/usr/bin/curl",
        "allowed": True,
        "matched_rule": "api",
        "reason": "endpoint allowed",
    }
    event.update(overrides)
    return event


def _audit_body(*events: dict, dropped: int = 0) -> dict:
    return {"events": list(events), "dropped": dropped}


def _instances(w, machine_public_id: str) -> dict[str, dict]:
    machine = next(
        r for r in _rows(w, "ai_sandbox_machines") if r["public_id"] == machine_public_id
    )
    return {
        r["sandbox_id"]: r
        for r in _rows(w, "ai_sandbox_instances")
        if r["machine_id"] == machine["id"]
    }


async def _publish_policies(client, w, team_headers) -> None:
    """Global, org a and team a1 policies, written through the admin API."""
    admin = team_headers("boss")
    assert (
        await _put(client, admin, {"scope_type": "global", "document": _GLOBAL_DOC})
    ).status_code == 201
    org = {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC}
    assert (await _put(client, admin, org)).status_code == 201
    team = {
        "scope_type": "team",
        "organization_id": w.org["a"],
        "team_id": w.t["a1"],
        "document": _TEAM_DOC,
    }
    assert (await _put(client, admin, team)).status_code == 201


async def _machine_for(client, rm_headers, token_kwargs=None, name="box-1"):
    token = await _issue_enrollment_token(client, rm_headers, **(token_kwargs or {}))
    machine_id, credential, _ = await _enrolled(client, token, name=name)
    return machine_id, credential
