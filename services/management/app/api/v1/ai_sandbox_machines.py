"""AI sandbox machine administration: enrollment tokens, machine listing and revocation.

Routes sit on the ``ai_sandbox_bp`` blueprint, so they share its ``/api/v1/ai-sandbox`` prefix
and its flag gate. Access: ``ai_sandbox:machine:write`` for token and revocation writes, and
``ai_sandbox:read`` for listings. Callers see only their own organisation. A platform admin
sees all of them and must name ``organization_id`` when creating a token.

Tenancy follows the policy routes: a foreign or unknown id answers the same 404, so the API does
not reveal other tenants' ids. Tokens and credentials are shown once, on creation, and never
appear in a list, an error body or a log.
"""

import asyncio
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

from penguin_dal.db import DB
from quart import jsonify, request
from sqlalchemy import insert, update

from shared.ai_sandbox.applied import layers_etag, policy_current
from shared.ai_sandbox.credentials import new_enrollment_token
from shared.auth.permissions import Permission

from ...extensions import db
from ...models_ai_sandbox import AISandboxEnrollmentToken, AISandboxMachine
from ._ai_sandbox_common import (
    BadFieldError,
    StoredPolicyError,
    _read_json_object,
    bad_field,
    caller_id,
    is_platform_admin,
    load_keyed_layers,
    machine_db_errors,
    model_table,
    org_exists,
    org_filter,
    query_int,
    require_ai_sandbox_enabled,
    require_db,
    strict_int,
    strict_int_range,
    strict_text,
    team_in_org,
    team_visible,
)
from ._pagination import PageRequest
from .ai_sandbox_policies import ai_sandbox_bp
from .auth import require_auth, require_scope

_NOT_FOUND = ({"error": "Not found"}, 404)
_DEFAULT_TOKEN_HOURS = 24
_MAX_TOKEN_HOURS = 168
#: A machine with no contact for this long is stale. Active means seen within the window.
STALE_AFTER = timedelta(minutes=15)
_MACHINE_STATUSES = ("active", "stale", "revoked")


def _ok(data: Any, status: int = 200, meta: dict[str, Any] | None = None) -> tuple[Any, int]:
    """A success envelope with a timestamp in ``meta``."""
    body_meta = {"timestamp": datetime.utcnow().isoformat(), **(meta or {})}
    return jsonify({"status": "success", "data": data, "meta": body_meta}), status


def _iso(value: datetime | None) -> str | None:
    """An ISO 8601 timestamp, or None when unset."""
    return value.isoformat() if value is not None else None


def _token_status(row: Any, now: datetime) -> str:
    """A token's state: revoked first, then used, then expired, otherwise active."""
    if row.revoked_at is not None:
        return "revoked"
    if row.used_at is not None:
        return "used"
    if row.expires_at <= now:
        return "expired"
    return "active"


def _token_out(row: Any, now: datetime) -> dict[str, Any]:
    """The public shape of a token. Never the token or its hash."""
    return {
        "id": int(row.id),
        "label": row.label,
        "team_id": None if row.team_id is None else int(row.team_id),
        "organization_id": int(row.organization_id),
        "expires_at": _iso(row.expires_at),
        "used_at": _iso(row.used_at),
        "revoked_at": _iso(row.revoked_at),
        "created_at": _iso(row.created_at),
        "status": _token_status(row, now),
    }


def _machine_status(row: Any, now: datetime) -> str:
    """A machine's state: revoked, else stale when its last contact is old, else active."""
    if row.revoked_at is not None:
        return "revoked"
    last_contact = row.last_seen_at or row.created_at
    return "stale" if last_contact < now - STALE_AFTER else "active"


def _machine_out(row: Any, now: datetime, effective_etag: str | None = None) -> dict[str, Any]:
    """The public shape of a machine. Never a credential hash.

    ``effective_etag`` is the etag of the policy that applies to the machine's scope, or None
    when it could not be computed. ``policy_current`` is judged from it.
    """
    return {
        "machine_id": row.public_id,
        "name": row.name,
        "platform": row.platform,
        "module_version": row.module_version,
        "organization_id": int(row.organization_id),
        "team_id": None if row.team_id is None else int(row.team_id),
        "status": _machine_status(row, now),
        "last_seen_at": _iso(row.last_seen_at),
        "created_at": _iso(row.created_at),
        "revoked_at": _iso(row.revoked_at),
        "applied_etag": row.applied_etag,
        "last_error": row.last_error,
        "policy_current": policy_current(
            row.applied_etag, effective_etag, revoked=row.revoked_at is not None
        ),
    }


def _scope_pair(row: Any) -> tuple[int, int | None]:
    """The (organisation, team) pair whose effective policy decides a machine's current state."""
    return int(row.organization_id), None if row.team_id is None else int(row.team_id)


def _effective_etag(database: DB, org_id: int, team_id: int | None) -> str | None:
    """The effective policy etag for one (organisation, team), or None if a layer is invalid."""
    try:
        keyed = load_keyed_layers(database, org_id, team_id)
    except StoredPolicyError:
        return None
    return layers_etag([policy for _, policy in keyed])


def _effective_etags(database: DB, rows: list[Any]) -> dict[tuple[int, int | None], str | None]:
    """One effective etag per distinct (organisation, team) among the rows that applied one.

    A revoked machine and a machine that never reported need no etag, so they add no read.
    """
    pairs = {_scope_pair(r) for r in rows if r.applied_etag is not None and r.revoked_at is None}
    return {pair: _effective_etag(database, pair[0], pair[1]) for pair in pairs}


def _insert_token(
    database: DB,
    values: dict[str, Any],
) -> int:
    """Insert one enrollment token row and return its id."""
    table = model_table(AISandboxEnrollmentToken)
    with database.engine.begin() as conn:
        result = conn.execute(insert(table).values(**values))
        return int(result.inserted_primary_key[0])


@ai_sandbox_bp.route("/enrollment-tokens", methods=["POST"])
@require_auth
@require_scope(Permission.AI_SANDBOX_MACHINE_WRITE)
@require_ai_sandbox_enabled
@machine_db_errors
async def create_enrollment_token() -> tuple:
    """Issue a single-use enrollment token. The token is shown in this response only."""
    body, refusal = await _read_json_object()
    if refusal is not None:
        return refusal
    body = body or {}
    try:
        label = strict_text("label", body.get("label"), 255)
        hours = strict_int_range(
            "expires_in_hours", body.get("expires_in_hours"), 1, _MAX_TOKEN_HOURS
        )
        team_id = strict_int("team_id", body.get("team_id"), 1)
        body_org = strict_int("organization_id", body.get("organization_id"), 1)
    except BadFieldError as exc:
        return bad_field(exc.name)
    # Same rule as the policy routes: a non-admin's body organisation is ignored, and a platform
    # admin who omits it is refused with the policy route's 400 body.
    org_id: int | None
    if is_platform_admin():
        if body_org is None:
            return jsonify({"error": "organization_id is required"}), 400
        org_id = body_org
    else:
        org_id = org_filter()
        if org_id is None:
            return _NOT_FOUND
    database = require_db(db)
    if not await asyncio.to_thread(org_exists, database, org_id):
        return _NOT_FOUND
    if team_id is not None and not await asyncio.to_thread(team_in_org, database, team_id, org_id):
        return _NOT_FOUND

    token, token_hash = new_enrollment_token()
    now = datetime.utcnow()
    expires_at = now + timedelta(hours=hours or _DEFAULT_TOKEN_HOURS)
    values = {
        "organization_id": org_id,
        "team_id": team_id,
        "token_hash": token_hash,
        "label": label,
        "created_by": caller_id(),
        "expires_at": expires_at,
        "used_at": None,
        "revoked_at": None,
        "created_at": now,
    }
    token_id = await asyncio.to_thread(_insert_token, database, values)
    data = _token_out(SimpleNamespace(**values, id=token_id), now) | {"token": token}
    response, status = _ok(data, 201)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@ai_sandbox_bp.route("/enrollment-tokens", methods=["GET"])
@require_auth
@require_scope(Permission.AI_SANDBOX_MACHINE_WRITE)
@require_ai_sandbox_enabled
@machine_db_errors
async def list_enrollment_tokens() -> tuple:
    """List enrollment tokens, paginated. Never a token or a hash."""
    database = require_db(db)
    org_id = org_filter()
    table = database.ai_sandbox_enrollment_tokens
    query = table.id > 0 if org_id is None else table.organization_id == org_id
    page = PageRequest.from_request()

    def _read() -> tuple[int, list[Any]]:
        total = database(query).count()
        return total, list(database(query).select(limitby=page.limitby, orderby=table.id))

    total, rows = await asyncio.to_thread(_read)
    now = datetime.utcnow()
    return _ok(
        [_token_out(r, now) for r in rows],
        200,
        {"total": total, **page.meta(total)},
    )


@ai_sandbox_bp.route("/enrollment-tokens/<int:token_id>", methods=["DELETE"])
@require_auth
@require_scope(Permission.AI_SANDBOX_MACHINE_WRITE)
@require_ai_sandbox_enabled
@machine_db_errors
async def revoke_enrollment_token(token_id: int) -> tuple:
    """Revoke an enrollment token. Repeating the call is harmless."""
    database = require_db(db)
    org_id = org_filter()
    found = await asyncio.to_thread(_revoke_token, database, token_id, org_id)
    if not found:
        return _NOT_FOUND
    return _ok({"id": token_id, "status": "revoked"})


def _revoke_token(database: DB, token_id: int, org_id: int | None) -> bool:
    """Set ``revoked_at`` on one token in the caller's scope. False when it is not visible."""
    table = database.ai_sandbox_enrollment_tokens
    scope = table.id == token_id
    if org_id is not None:
        scope = scope & (table.organization_id == org_id)
    if database(scope).select().first() is None:
        return False
    core = model_table(AISandboxEnrollmentToken)
    with database.engine.begin() as conn:
        conn.execute(
            update(core)
            .where(core.c.id == token_id, core.c.revoked_at.is_(None))
            .values(revoked_at=datetime.utcnow())
        )
    return True


def _status_arg() -> str | None:
    """The ``status`` query value, checked against the known states, or None when absent."""
    raw = request.args.get("status")
    if raw is None or raw == "":
        return None
    if raw not in _MACHINE_STATUSES:
        raise BadFieldError("status")
    return raw


def _machine_filter(
    database: DB, org_id: int | None, team_id: int | None, status: str | None, now: datetime
) -> Any:
    """The penguin-dal filter for a machine listing.

    Status follows the same rule as ``_machine_status``: last contact is ``last_seen_at``, or
    ``created_at`` when the machine has never been seen. The ``== None`` comparisons are the
    penguin-dal way to write IS NULL.
    """
    table = database.ai_sandbox_machines
    cutoff = now - STALE_AFTER
    query = table.id > 0
    if org_id is not None:
        query = query & (table.organization_id == org_id)
    if team_id is not None:
        query = query & (table.team_id == team_id)
    never_seen_and_old = (table.last_seen_at == None) & (table.created_at < cutoff)  # noqa: E711
    stale = (table.last_seen_at < cutoff) | never_seen_and_old
    never_seen_and_recent = (table.last_seen_at == None) & (table.created_at >= cutoff)  # noqa: E711
    active = (table.last_seen_at >= cutoff) | never_seen_and_recent
    if status == "revoked":
        query = query & (table.revoked_at != None)  # noqa: E711
    elif status == "active":
        query = query & (table.revoked_at == None) & active  # noqa: E711
    elif status == "stale":
        query = query & (table.revoked_at == None) & stale  # noqa: E711
    return query


@ai_sandbox_bp.route("/machines", methods=["GET"])
@require_auth
@require_scope(Permission.AI_SANDBOX_READ)
@require_ai_sandbox_enabled
@machine_db_errors
async def list_machines() -> tuple:
    """List machines, paginated, filtered by ``team_id`` and ``status``."""
    try:
        team_id = query_int("team_id", 1)
        status = _status_arg()
    except BadFieldError as exc:
        return bad_field(exc.name)
    database = require_db(db)
    org_id = org_filter()
    if team_id is not None and not await asyncio.to_thread(team_visible, database, team_id, org_id):
        return _NOT_FOUND
    now = datetime.utcnow()
    query = _machine_filter(database, org_id, team_id, status, now)
    page = PageRequest.from_request()
    table = database.ai_sandbox_machines

    def _read() -> tuple[int, list[Any], dict[tuple[int, int | None], str | None]]:
        total = database(query).count()
        rows = list(database(query).select(limitby=page.limitby, orderby=table.id))
        return total, rows, _effective_etags(database, rows)

    total, rows, etags = await asyncio.to_thread(_read)
    out = [_machine_out(r, now, etags.get(_scope_pair(r))) for r in rows]
    return _ok(out, 200, {"total": total, **page.meta(total)})


@ai_sandbox_bp.route("/machines/<uuid:machine_id>/revoke", methods=["POST"])
@require_auth
@require_scope(Permission.AI_SANDBOX_MACHINE_WRITE)
@require_ai_sandbox_enabled
@machine_db_errors
async def revoke_machine(machine_id: uuid.UUID) -> tuple:
    """Revoke a machine. Its credentials stop working at once, with 410. Idempotent."""
    public_id = str(machine_id)
    database = require_db(db)
    org_id = org_filter()
    found = await asyncio.to_thread(_revoke_machine, database, public_id, org_id)
    if not found:
        return _NOT_FOUND
    return _ok({"machine_id": public_id, "status": "revoked"})


def _revoke_machine(database: DB, public_id: str, org_id: int | None) -> bool:
    """Set ``revoked_at`` on one machine in the caller's scope. False when it is not visible."""
    table = database.ai_sandbox_machines
    scope = table.public_id == public_id
    if org_id is not None:
        scope = scope & (table.organization_id == org_id)
    row = database(scope).select().first()
    if row is None:
        return False
    core = model_table(AISandboxMachine)
    with database.engine.begin() as conn:
        conn.execute(
            update(core)
            .where(core.c.id == row.id, core.c.revoked_at.is_(None))
            .values(revoked_at=datetime.utcnow())
        )
    return True
