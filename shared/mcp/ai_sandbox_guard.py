"""Whether AI sandbox rows still reference an organisation or team.

Used by the organisation and team delete tools. The ai_sandbox tables may be absent on an
install that never migrated them, so a missing table simply has no references.
"""

from __future__ import annotations

import sqlalchemy as sa

from shared.mcp.ai_sandbox_tables import (
    ai_sandbox_enrollment_tokens,
    ai_sandbox_machines,
    ai_sandbox_policies,
)


def ai_sandbox_refs_exist(
    engine: sa.Engine, *, org_id: int | None = None, team_id: int | None = None
) -> bool:
    """True when a policy, enrollment token or machine row points at the org or team.

    Pass exactly one of ``org_id`` or ``team_id``. All values are bound parameters.
    """
    if (org_id is None) == (team_id is None):
        raise ValueError("pass exactly one of org_id or team_id")
    column = "organization_id" if org_id is not None else "team_id"
    target = org_id if org_id is not None else team_id
    tables = (ai_sandbox_policies, ai_sandbox_enrollment_tokens, ai_sandbox_machines)
    with engine.connect() as conn:
        present = sa.inspect(conn)
        for table in tables:
            if not present.has_table(table.name):
                continue
            hit = conn.execute(
                sa.select(sa.literal(1))
                .select_from(table)
                .where(table.c[column] == target)
                .limit(1)
            ).first()
            if hit is not None:
                return True
    return False
