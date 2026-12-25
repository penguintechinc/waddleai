"""Helpers shared by the AI sandbox read and write adapters: time, JSON, row shapes, tenancy."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa

from shared.mcp.ai_sandbox_errors import AiSandboxNotFoundError
from shared.mcp.ai_sandbox_tables import organizations, teams

GLOBAL_SCOPE_KEY = "global"
STALE_AFTER = timedelta(minutes=15)


def utc_now() -> datetime:
    """Naive UTC now, as the schema stores timestamps."""
    return datetime.now(UTC).replace(tzinfo=None)


def iso(value: datetime | None) -> str | None:
    """ISO 8601 text, or None when unset."""
    return value.isoformat() if value is not None else None


def json_value(value: Any) -> Any:
    """A JSON column read back as text on some drivers, as a mapping everywhere else."""
    return json.loads(value) if isinstance(value, str) else value


def policy_out(row: Any) -> dict[str, Any]:
    """The public shape of one policy. Never a hash."""
    return {
        "id": int(row["id"]),
        "scope_type": row["scope_type"],
        "scope_key": row["scope_key"],
        "organization_id": row["organization_id"],
        "team_id": row["team_id"],
        "revision": int(row["revision"]),
        "document": json_value(row["document"]),
        "updated_by": row["updated_by"],
        "updated_at": iso(row["updated_at"]),
    }


def machine_status(row: Any, now: datetime) -> str:
    """Revoked, else stale when last contact is old, else active. Matches the HTTP routes."""
    if row["revoked_at"] is not None:
        return "revoked"
    last_contact = row["last_seen_at"] or row["created_at"]
    return "stale" if last_contact < now - STALE_AFTER else "active"


def require_org(conn: sa.Connection, org_id: int) -> None:
    """Raise NotFound unless the organisation exists."""
    found = conn.execute(sa.select(organizations.c.id).where(organizations.c.id == org_id)).first()
    if found is None:
        raise AiSandboxNotFoundError("organization not found")


def require_team(conn: sa.Connection, team_id: int, org_id: int) -> None:
    """Raise NotFound unless the team exists and belongs to ``org_id``."""
    found = conn.execute(
        sa.select(teams.c.id).where(teams.c.id == team_id, teams.c.organization_id == org_id)
    ).first()
    if found is None:
        raise AiSandboxNotFoundError("team not found in organization")
