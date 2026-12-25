"""Shared fixtures and helpers for the AI sandbox policy API tests.

Import the fixtures a test module needs by name, as ``team_fixtures`` is registered. Tasks that
exercise the AI sandbox HTTP surface reuse these helpers rather than copying them.
"""

from typing import Any

import pytest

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


def _corrupt_stored_document(w, scope_key: str, raw: str) -> None:
    """Overwrite a stored document with text that no longer parses, bypassing the API."""
    with w.db.engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE ai_sandbox_policies SET document = ? WHERE scope_key = ?", (raw, scope_key)
        )
