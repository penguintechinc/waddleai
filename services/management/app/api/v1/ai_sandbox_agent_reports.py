"""Machine reports: ``POST /agent/status`` and ``POST /agent/audit``.

Status replaces the machine's sandbox list in one transaction. A sandbox the report leaves out
becomes stopped, and stopped rows older than the audit retention are pruned, so the table stays
bounded. Audit upload is idempotent per ``(machine, event_id)``: a retried batch is counted as
duplicates, never stored twice, and a unique-key race is retried once.

Bodies are read whole, measured against a byte cap, and only then parsed. Tenancy comes from the
machine credential alone; nothing in a body can name another machine or organisation.
"""

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from typing import Any

from prometheus_client import Counter
from quart import current_app, g, jsonify, request
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.exceptions import RequestEntityTooLarge

from ...extensions import db
from ...models_ai_sandbox import AISandboxAuditEvent, AISandboxInstance, AISandboxMachine
from ._ai_sandbox_common import (
    BadFieldError,
    bad_field,
    machine_db_error,
    model_table,
    ok_response,
    require_db,
)
from .ai_sandbox_agent import ai_sandbox_agent_bp, require_machine
from .ai_sandbox_agent_validate import TooLargeError, validate_audit, validate_status

logger = logging.getLogger(__name__)

_DEFAULT_RETENTION_DAYS = 30

#: Longest retention accepted, in days. Above this the setting is clamped, so the cutoff stays
#: inside the datetime range.
_MAX_RETENTION_DAYS = 3650
_RETENTION_ENV = "AI_SANDBOX_AUDIT_RETENTION_DAYS"

#: Events a machine reported as dropped before upload. Operators alert on this counter.
AUDIT_DROPPED = Counter(
    "waddleai_ai_sandbox_audit_dropped",
    "Audit events a sandbox machine reported as dropped before upload",
)


def audit_retention_days() -> int:
    """Retention for audit events and stopped sandbox rows, from the environment.

    Unset means 30 days. Above 3650 it is clamped to 3650, with a warning. An unparseable or
    non-positive value means 30 days, with a warning, so a typo can never turn retention off.
    """
    raw = os.getenv(_RETENTION_ENV)
    if raw is None:
        return _DEFAULT_RETENTION_DAYS
    try:
        days = int(raw)
    except ValueError:
        days = 0
    if days <= 0:
        logger.warning(
            "%s=%r is invalid; using %d days", _RETENTION_ENV, raw, _DEFAULT_RETENTION_DAYS
        )
        return _DEFAULT_RETENTION_DAYS
    if days > _MAX_RETENTION_DAYS:
        logger.warning(
            "%s=%r is above the maximum; using %d days", _RETENTION_ENV, raw, _MAX_RETENTION_DAYS
        )
        return _MAX_RETENTION_DAYS
    return days


def _error(message: str, status: int) -> tuple[Any, int]:
    return jsonify({"error": message}), status


def _too_large() -> tuple[Any, int]:
    """The one 413 body for an over-cap report, naming the app's body limit."""
    limit = int(current_app.config["MAX_CONTENT_LENGTH"])
    return jsonify({"error": "Request body too large", "max_bytes": limit}), 413


@ai_sandbox_agent_bp.errorhandler(RequestEntityTooLarge)
async def _body_too_large(_exc: RequestEntityTooLarge) -> tuple[Any, int]:
    """A body the framework refuses before the route runs gets the same 413 shape."""
    return _too_large()


async def _read_json_object() -> tuple[dict[str, Any] | None, tuple[Any, int] | None]:
    """Read the body under the app's byte cap, then parse it.

    Returns ``(body, None)`` or ``(None, refusal)``. Nesting past the parser's depth is a bad body.
    """
    raw = await request.get_data(cache=False)
    if len(raw) > int(current_app.config["MAX_CONTENT_LENGTH"]):
        return None, _too_large()
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, bad_field("body")
    if not isinstance(body, dict):
        return None, bad_field("body")
    return body, None


def _apply_status(
    database: Any,
    machine_id: int,
    applied_etag: str | None,
    rows: list[dict[str, Any]],
    last_error: str | None,
    now: datetime,
    retention_days: int,
) -> str:
    """Store one status report in one transaction. Returns ``"stored"`` or ``"revoked"``."""
    machines = model_table(AISandboxMachine)
    instances = model_table(AISandboxInstance)
    with database.engine.begin() as conn:
        locked = conn.execute(
            update(machines)
            .where(machines.c.id == machine_id, machines.c.revoked_at.is_(None))
            .values(applied_etag=applied_etag, last_error=last_error)
        )
        if locked.rowcount != 1:
            return "revoked"
        existing = {
            r.sandbox_id: r
            for r in conn.execute(
                select(instances.c.id, instances.c.sandbox_id, instances.c.state).where(
                    instances.c.machine_id == machine_id
                )
            )
        }
        reported: set[str] = set()
        for row in rows:
            sandbox_id = row["sandbox_id"]
            reported.add(sandbox_id)
            values: dict[str, Any] = {
                "agent": row["agent"],
                "state": row["state"],
                "started_at": row["started_at"],
                "updated_at": now,
            }
            current = existing.get(sandbox_id)
            if row["state"] == "stopped" or (current is not None and current.state == "stopped"):
                values.update(stop_requested_at=None, stop_requested_by=None)
            if current is None:
                conn.execute(
                    insert(instances).values(machine_id=machine_id, sandbox_id=sandbox_id, **values)
                )
            else:
                conn.execute(update(instances).where(instances.c.id == current.id).values(**values))
        for sandbox_id, current in existing.items():
            if sandbox_id not in reported and current.state == "running":
                conn.execute(
                    update(instances)
                    .where(instances.c.id == current.id)
                    .values(
                        state="stopped",
                        stop_requested_at=None,
                        stop_requested_by=None,
                        updated_at=now,
                    )
                )
        conn.execute(
            delete(instances).where(
                instances.c.machine_id == machine_id,
                instances.c.state == "stopped",
                instances.c.updated_at < now - timedelta(days=retention_days),
            )
        )
    return "stored"


@ai_sandbox_agent_bp.route("/status", methods=["POST"])
@require_machine
async def status() -> tuple:
    """Record what the machine is running, and the policy etag it has applied."""
    body, refusal = await _read_json_object()
    if refusal is not None:
        return refusal
    try:
        applied, rows, last_error = validate_status(body or {})
    except BadFieldError as exc:
        return bad_field(exc.name)
    except TooLargeError:
        return _error("Too many sandboxes in one report", 413)
    machine = g.machine
    try:
        outcome = await asyncio.to_thread(
            _apply_status,
            require_db(db),
            machine["id"],
            applied,
            rows,
            last_error,
            datetime.utcnow(),
            audit_retention_days(),
        )
    except SQLAlchemyError as exc:
        return machine_db_error(exc, "status")
    if outcome == "revoked":
        return _error("Machine revoked", 410)
    return ok_response({"recorded": len(rows)})


def _existing_event_ids(database: Any, machine_db_id: int, event_ids: list[str]) -> set[str]:
    """Read-only: which of ``event_ids`` this machine has already stored."""
    if not event_ids:
        return set()
    table = model_table(AISandboxAuditEvent)
    with database.engine.connect() as conn:
        rows = conn.execute(
            select(table.c.event_id).where(
                table.c.machine_id == machine_db_id, table.c.event_id.in_(event_ids)
            )
        )
        return {r.event_id for r in rows}


def _insert_events(
    database: Any,
    machine: dict[str, Any],
    events: list[dict[str, Any]],
    now: datetime,
    retention_days: int,
) -> None:
    """Insert the new events and prune this machine's old ones, in one transaction."""
    table = model_table(AISandboxAuditEvent)
    with database.engine.begin() as conn:
        if events:
            conn.execute(
                insert(table),
                [
                    {
                        **event,
                        "machine_id": machine["id"],
                        "organization_id": machine["organization_id"],
                        "received_at": now,
                    }
                    for event in events
                ],
            )
        conn.execute(
            delete(table).where(
                table.c.machine_id == machine["id"],
                table.c.received_at < now - timedelta(days=retention_days),
            )
        )


def _store_events(
    database: Any,
    machine: dict[str, Any],
    events: list[dict[str, Any]],
    now: datetime,
    retention_days: int,
) -> tuple[int, int]:
    """Store a batch. Returns ``(accepted, duplicates)``.

    The existing ids are read before the write. If a concurrent upload stores one of them in
    between, the insert meets the unique key, and the batch is re-read and retried once.
    """
    unique: dict[str, dict[str, Any]] = {}
    batch_duplicates = 0
    for event in events:
        if event["event_id"] in unique:
            batch_duplicates += 1
        else:
            unique[event["event_id"]] = event
    ids = list(unique)
    for attempt in range(2):
        found = _existing_event_ids(database, machine["id"], ids)
        fresh = [unique[i] for i in ids if i not in found]
        try:
            _insert_events(database, machine, fresh, now, retention_days)
        except IntegrityError:
            if attempt == 1:
                raise
            continue
        return len(fresh), batch_duplicates + len(found)
    raise RuntimeError("unreachable: the loop returns or raises")


@ai_sandbox_agent_bp.route("/audit", methods=["POST"])
@require_machine
async def audit() -> tuple:
    """Store a batch of sandbox proxy decisions and count the machine's dropped events."""
    body, refusal = await _read_json_object()
    if refusal is not None:
        return refusal
    try:
        events, dropped = validate_audit(body or {})
    except BadFieldError as exc:
        return bad_field(exc.name)
    except TooLargeError:
        return _error("Too many events in one upload", 413)
    machine = g.machine
    try:
        accepted, duplicates = await asyncio.to_thread(
            _store_events,
            require_db(db),
            machine,
            events,
            datetime.utcnow(),
            audit_retention_days(),
        )
    except SQLAlchemyError as exc:
        return machine_db_error(exc, "audit")
    # A non-empty batch with nothing newly accepted is a retry of a stored batch, so its dropped
    # count was already counted when the batch was first stored.
    if dropped and (accepted or not events):
        logger.warning("sandbox machine reported %d dropped audit events", dropped)
        AUDIT_DROPPED.inc(dropped)
    return ok_response({"accepted": accepted, "duplicates": duplicates})
