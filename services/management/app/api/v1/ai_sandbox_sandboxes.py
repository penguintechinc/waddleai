"""Operator views of sandboxes: ``GET /sandboxes`` and the stop request.

A stop request does not kill anything. It stamps ``stop_requested_at`` on a running sandbox, and
the machine learns of it on its next sync. A repeat request keeps the first stamp and actor.
Tenancy follows the machine routes: a foreign or unknown machine answers the same 404.
"""

import asyncio
import uuid
from datetime import datetime
from typing import Any

from penguin_dal.db import DB
from quart import request
from sqlalchemy import select, update

from shared.auth.permissions import Permission

from ...extensions import db
from ...models_ai_sandbox import AISandboxInstance, AISandboxMachine
from ._ai_sandbox_common import (
    BadFieldError,
    bad_field,
    caller_id,
    machine_db_errors,
    model_table,
    ok_response,
    org_filter,
    require_ai_sandbox_enabled,
    require_db,
)
from ._pagination import PageRequest
from .ai_sandbox_agent_validate import sandbox_id_ok
from .ai_sandbox_policies import ai_sandbox_bp
from .auth import require_auth, require_scope

_NOT_FOUND = ({"error": "Not found"}, 404)
_STATES = ("running", "stopped")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def canonical_machine_id(raw: str) -> str:
    """A machine id query value as a canonical UUID string. Anything else is refused."""
    try:
        return str(uuid.UUID(raw))
    except ValueError as exc:
        raise BadFieldError("machine_id") from exc


def visible_machine_id(database: DB, public_id: str, org_id: int | None) -> int | None:
    """The internal id of a machine in the caller's scope, or None.

    Revoked machines are included.
    """
    table = model_table(AISandboxMachine)
    scope = table.c.public_id == public_id
    if org_id is not None:
        scope = scope & (table.c.organization_id == org_id)
    with database.engine.connect() as conn:
        row = conn.execute(select(table.c.id).where(scope)).first()
    return None if row is None else int(row.id)


def _state_arg() -> str | None:
    raw = request.args.get("state")
    if raw is None or raw == "":
        return None
    if raw not in _STATES:
        raise BadFieldError("state")
    return raw


def _list_sandboxes(
    database: DB,
    org_id: int | None,
    state: str | None,
    machine_db_id: int | None,
    page: PageRequest,
) -> tuple[int, list[dict[str, Any]]]:
    instances = model_table(AISandboxInstance)
    machines = model_table(AISandboxMachine)
    scope = []
    if org_id is not None:
        scope.append(machines.c.organization_id == org_id)
    if state is not None:
        scope.append(instances.c.state == state)
    if machine_db_id is not None:
        scope.append(instances.c.machine_id == machine_db_id)
    base = select(instances, machines.c.public_id, machines.c.organization_id).select_from(
        instances.join(machines, instances.c.machine_id == machines.c.id)
    )
    for clause in scope:
        base = base.where(clause)
    count_stmt = select(instances.c.id).select_from(
        instances.join(machines, instances.c.machine_id == machines.c.id)
    )
    for clause in scope:
        count_stmt = count_stmt.where(clause)
    ordered = (
        base.order_by(instances.c.updated_at.desc(), instances.c.id.desc())
        .offset(page.limitby[0])
        .limit(page.limitby[1])
    )
    with database.engine.connect() as conn:
        total = len(conn.execute(count_stmt).all())
        rows = conn.execute(ordered).all()
    items = [
        {
            "id": int(r.id),
            "sandbox_id": r.sandbox_id,
            "machine_id": r.public_id,
            "organization_id": int(r.organization_id),
            "agent": r.agent,
            "state": r.state,
            "pending_stop": r.stop_requested_at is not None,
            "started_at": _iso(r.started_at),
            "stop_requested_at": _iso(r.stop_requested_at),
            "updated_at": _iso(r.updated_at),
        }
        for r in rows
    ]
    return total, items


@ai_sandbox_bp.route("/sandboxes", methods=["GET"])
@require_auth
@require_scope(Permission.AI_SANDBOX_READ)
@require_ai_sandbox_enabled
@machine_db_errors
async def list_sandboxes() -> tuple:
    """List sandboxes in the caller's scope. Filters: ``state`` and ``machine_id``."""
    try:
        state = _state_arg()
        raw_machine = request.args.get("machine_id")
        public_id = canonical_machine_id(raw_machine) if raw_machine else None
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
        _list_sandboxes, database, org_id, state, machine_db_id, page
    )
    return ok_response(items, 200, page.meta(total))


def _request_stop(
    database: DB, public_id: str, sandbox_id: str, org_id: int | None, actor: int | None
) -> int:
    """Stamp one running sandbox for stop, in one transaction.

    Returns an HTTP status: 202 accepted (a repeat keeps the first stamp), 404 not visible or not
    reported, 409 the machine is revoked or the sandbox has already stopped.
    """
    machines = model_table(AISandboxMachine)
    instances = model_table(AISandboxInstance)
    with database.engine.begin() as conn:
        scope = machines.c.public_id == public_id
        if org_id is not None:
            scope = scope & (machines.c.organization_id == org_id)
        machine = conn.execute(select(machines.c.id, machines.c.revoked_at).where(scope)).first()
        if machine is None:
            return 404
        if machine.revoked_at is not None:
            return 409
        instance = conn.execute(
            select(instances.c.id, instances.c.state, instances.c.stop_requested_at).where(
                instances.c.machine_id == machine.id, instances.c.sandbox_id == sandbox_id
            )
        ).first()
        if instance is None:
            return 404
        if instance.state != "running":
            return 409
        if instance.stop_requested_at is None:
            conn.execute(
                update(instances)
                .where(instances.c.id == instance.id)
                .values(stop_requested_at=datetime.utcnow(), stop_requested_by=actor)
            )
    return 202


@ai_sandbox_bp.route("/machines/<uuid:machine_id>/sandboxes/<sandbox_id>/stop", methods=["POST"])
@require_auth
@require_scope(Permission.AI_SANDBOX_MACHINE_WRITE)
@require_ai_sandbox_enabled
@machine_db_errors
async def request_stop(machine_id: uuid.UUID, sandbox_id: str) -> tuple:
    """Ask a machine to stop one sandbox. The machine acts on its next sync."""
    if not sandbox_id_ok(sandbox_id):
        return bad_field("sandbox_id")
    database = require_db(db)
    org_id = org_filter()
    status = await asyncio.to_thread(
        _request_stop, database, str(machine_id), sandbox_id, org_id, caller_id()
    )
    if status == 404:
        return _NOT_FOUND
    if status == 409:
        return {"error": "Sandbox cannot be stopped in its current state"}, 409
    return ok_response(
        {"machine_id": str(machine_id), "sandbox_id": sandbox_id, "status": "stop_requested"}, 202
    )
