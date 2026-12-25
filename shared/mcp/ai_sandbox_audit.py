"""The audit row an AI sandbox MCP write leaves behind, inside the write's transaction.

The row names the tool as ``/mcp/admin/<tool>`` with method ``MCP`` and the same success code
the HTTP route answers. It never carries document content. If the insert fails, the caller's
transaction rolls back with the change it describes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from shared.mcp.ai_sandbox_tables import audit_log

_METHOD = "MCP"
_PATH_MAX = 512
_RESOURCE_MAX = 255


def write_audit_row(
    conn: Any,
    *,
    tool: str,
    status_code: int,
    user_id: int | None,
    organization_id: int | None,
    resource_id: str | None,
) -> None:
    """Insert one audit row on ``conn``, which must be the caller's open transaction."""
    conn.execute(
        audit_log.insert().values(
            created_at=datetime.now(UTC).replace(tzinfo=None),
            user_id=user_id,
            organization_id=organization_id,
            method=_METHOD,
            path=f"/mcp/admin/{tool}"[:_PATH_MAX],
            resource_id=None if resource_id is None else resource_id[:_RESOURCE_MAX],
            status_code=status_code,
        )
    )
