"""Operator search of sandbox audit events: ``GET /audit``.

Events are newest first by ``occurred_at``, with the row id as a stable tiebreak. ``since`` is
inclusive and ``until`` is exclusive, both on ``occurred_at``. Tenancy follows the other admin
reads: a platform admin sees every organisation, anyone else only their own, and a foreign or
unknown ``machine_id`` is the same 404.
"""

import asyncio
from datetime import datetime
from typing import Any

from penguin_dal.db import DB
from quart import request
from sqlalchemy import select

from shared.auth.permissions import Permission

from ...extensions import db
from ...models_ai_sandbox import AISandboxAuditEvent, AISandboxMachine
from ._ai_sandbox_common import (
    BadFieldError,
    bad_field,
    machine_db_errors,
    model_table,
    ok_response,
    org_filter,
    require_ai_sandbox_enabled,
    require_db,
)
from ._pagination import PageRequest
from .ai_sandbox_agent_validate import parse_aware_time
from .ai_sandbox_policies import ai_sandbox_bp
from .ai_sandbox_sandboxes import canonical_machine_id, visible_machine_id
from .auth import require_auth, require_scope

_NOT_FOUND = ({"error": "Not found"}, 404)


def _allowed_arg() -> bool | None:
    raw = request.args.get("allowed")
    if raw is None or raw == "":
        return None
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise BadFieldError("allowed")


def _time_args() -> tuple[datetime | None, datetime | None]:
    raw_since = request.args.get("since")
    raw_until = request.args.get("until")
    since = parse_aware_time("since", raw_since) if raw_since else None
    until = parse_aware_time("until", raw_until) if raw_until else None
    if since is not None and until is not None and since > until:
        raise BadFieldError("since")
    return since, until


def _search(
    database: DB,
    org_id: int | None,
    machine_db_id: int | None,
    allowed: bool | None,
    since: datetime | None,
    until: datetime | None,
    page: PageRequest,
) -> tuple[int, list[dict[str, Any]]]:
    events = model_table(AISandboxAuditEvent)
    machines = model_table(AISandboxMachine)
    join = events.join(machines, events.c.machine_id == machines.c.id)
    scope: list[Any] = []
    if org_id is not None:
        scope.append(events.c.organization_id == org_id)
    if machine_db_id is not None:
        scope.append(events.c.machine_id == machine_db_id)
    if allowed is not None:
        scope.append(events.c.allowed == allowed)
    if since is not None:
        scope.append(events.c.occurred_at >= since)
    if until is not None:
        scope.append(events.c.occurred_at < until)

    def _filtered(stmt: Any) -> Any:
        for clause in scope:
            stmt = stmt.where(clause)
        return stmt

    count_stmt = _filtered(select(events.c.id).select_from(join))
    rows_stmt = (
        _filtered(
            select(
                events,
                machines.c.public_id,
            ).select_from(join)
        )
        .order_by(events.c.occurred_at.desc(), events.c.id.desc())
        .offset(page.limitby[0])
        .limit(page.limitby[1])
    )
    with database.engine.connect() as conn:
        total = len(conn.execute(count_stmt).all())
        rows = conn.execute(rows_stmt).all()
    items = [
        {
            "id": int(r.id),
            "machine_id": r.public_id,
            "organization_id": int(r.organization_id),
            "event_id": r.event_id,
            "occurred_at": r.occurred_at.isoformat(),
            "sandbox_id": r.sandbox_id,
            "host": r.host,
            "port": r.port,
            "binary_path": r.binary_path,
            "allowed": bool(r.allowed),
            "matched_rule": r.matched_rule,
            "reason": r.reason,
            "received_at": r.received_at.isoformat(),
        }
        for r in rows
    ]
    return total, items


@ai_sandbox_bp.route("/audit", methods=["GET"])
@require_auth
@require_scope(Permission.AI_SANDBOX_READ)
@require_ai_sandbox_enabled
@machine_db_errors
async def search_audit() -> tuple:
    """Search audit events in the caller's scope. Filters: machine_id, allowed, since, until."""
    try:
        raw_machine = request.args.get("machine_id")
        public_id = canonical_machine_id(raw_machine) if raw_machine else None
        allowed = _allowed_arg()
        since, until = _time_args()
    except BadFieldError as exc:
        return bad_field(exc.name)
    database = require_db(db)
    org_id = org_filter()
    machine_db_id: int | None = None
    if public_id is not None:
        machine_db_id = await asyncio.to_thread(visible_machine_id, database, public_id, org_id)
        if machine_db_id is None:
            return _NOT_FOUND
    page = PageRequest.from_request()
    total, items = await asyncio.to_thread(
        _search, database, org_id, machine_db_id, allowed, since, until, page
    )
    return ok_response(items, 200, page.meta(total))
