"""Machine-facing routes: enrollment and credential rotation, plus the ``require_machine`` gate.

Machines never use a user JWT. They enroll once with a single-use enrollment token, then
authenticate every call with their machine credential, ``wasm_<public_id>.<secret>``.

Rotation is two-phase. ``POST /agent/credential/rotate`` authenticated with the current
credential stores a new credential as *pending* and returns it once. The current credential keeps
working. The first request made with the pending credential promotes it atomically. A rotate
call made with the pending credential is that confirmation, so it answers with the new expiry
and issues no further pending credential.

Every route here answers 503 ``feature_disabled`` while the AI sandbox flag is off, before any
credential is read.
"""

import asyncio
import hmac
import logging
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, cast

from penguin_dal.db import DB
from quart import Blueprint, g, jsonify, request
from sqlalchemy import Table, insert, or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from shared.ai_sandbox.credentials import (
    hash_enrollment_token,
    new_machine_credential,
    new_public_id,
    parse_machine_credential,
)
from shared.utils.feature_flags import is_feature_enabled

from ...extensions import db
from ...models_ai_sandbox import AISandboxEnrollmentToken, AISandboxMachine
from ._ai_sandbox_common import (
    AI_SANDBOX_FLAG,
    BadFieldError,
    bad_field,
    machine_db_error,
    strict_text,
)

logger = logging.getLogger(__name__)

#: Lifetime of a machine credential, from issue or from promotion.
CREDENTIAL_LIFETIME = timedelta(days=90)

#: ``last_seen_at`` is written at most once per this interval, so an active machine does not
#: cause a write on every request.
LAST_SEEN_INTERVAL = timedelta(minutes=1)

#: Distinct id for the flag check. The agent routes have no organisation until they authenticate.
_AGENT_FLAG_DISTINCT_ID = "ai-sandbox-agent"


def _table(model: type) -> Table:
    """The SQLAlchemy ``Table`` behind a model, typed for Core statements."""
    return cast(Table, model.__table__)  # type: ignore[attr-defined]


ai_sandbox_agent_bp = Blueprint("ai_sandbox_agent", __name__, url_prefix="/agent")


class _RefusedError(Exception):
    """Raised inside a transaction to roll it back and answer ``status`` with ``message``."""

    def __init__(self, status: int, message: str) -> None:
        """Record the status and the fixed message to return."""
        super().__init__(message)
        self.status = status
        self.message = message


def _db() -> DB:
    """Return the process-wide penguin-dal handle, narrowed away from ``None``."""
    if db is None:
        raise RuntimeError("database not initialized")
    return db


def _new_public_id() -> str:
    """A fresh machine public id. A module-level seam so tests can force a collision."""
    return new_public_id()


def _secret_response(data: dict[str, Any], status: int) -> tuple[Any, int]:
    """A success envelope that carries a credential. Marked uncacheable."""
    response = jsonify(
        {
            "status": "success",
            "data": data,
            "meta": {"timestamp": datetime.utcnow().isoformat()},
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response, status


def _invalid_enrollment() -> tuple[Any, int]:
    """The one 401 for every bad enrollment token, so a caller cannot tell which check failed."""
    return jsonify({"error": "Invalid enrollment token"}), 401


def _invalid_credential() -> tuple[Any, int]:
    """The one 401 for every bad machine credential."""
    return jsonify({"error": "Invalid machine credential"}), 401


def _bearer() -> str | None:
    """The bearer value of the Authorization header, or None when it is absent or not bearer."""
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    if scheme != "Bearer" or not value.strip():
        return None
    return value.strip()


def _agent_enabled(f: Any) -> Any:
    """Answer 503 ``feature_disabled`` while the flag is off, before any credential is read."""

    @wraps(f)
    async def decorated_function(*args: Any, **kwargs: Any) -> Any:
        enabled = await asyncio.to_thread(
            is_feature_enabled,
            AI_SANDBOX_FLAG,
            distinct_id=_AGENT_FLAG_DISTINCT_ID,
            default=False,
        )
        if not enabled:
            return jsonify({"error": "feature_disabled"}), 503
        return await f(*args, **kwargs)

    return decorated_function


def _promote(database: DB, machine_id: int, presented_hash: str, now: datetime) -> bool:
    """Make the pending credential current in one conditional write.

    The WHERE clause names the pending hash, so of two racing requests only one can change the row.
    """
    table = _table(AISandboxMachine)
    with database.engine.begin() as conn:
        result = conn.execute(
            update(table)
            .where(
                table.c.id == machine_id,
                table.c.pending_credential_hash == presented_hash,
                table.c.revoked_at.is_(None),
            )
            .values(
                credential_hash=presented_hash,
                pending_credential_hash=None,
                credential_expires_at=now + CREDENTIAL_LIFETIME,
            )
        )
    return result.rowcount == 1


def _touch_last_seen(database: DB, machine_id: int, now: datetime) -> None:
    """Write ``last_seen_at`` only when it is missing or older than ``LAST_SEEN_INTERVAL``."""
    table = _table(AISandboxMachine)
    with database.engine.begin() as conn:
        conn.execute(
            update(table)
            .where(
                table.c.id == machine_id,
                or_(
                    table.c.last_seen_at.is_(None),
                    table.c.last_seen_at < now - LAST_SEEN_INTERVAL,
                ),
            )
            .values(last_seen_at=now)
        )


def _authenticate(database: DB, public_id: str, presented_hash: str) -> dict[str, Any] | str:
    """Check a presented credential against a machine row.

    Returns the machine context on success, or ``"unauthorized"`` or ``"revoked"``. A correct
    credential for a revoked machine is ``"revoked"``. A wrong secret is always ``"unauthorized"``.
    Synchronous: call it through ``asyncio.to_thread``.
    """
    row = database(database.ai_sandbox_machines.public_id == public_id).select().first()
    if row is None:
        return "unauthorized"
    current_match = hmac.compare_digest(presented_hash, row.credential_hash)
    pending = row.pending_credential_hash
    pending_match = pending is not None and hmac.compare_digest(presented_hash, pending)
    if not (current_match or pending_match):
        return "unauthorized"
    if row.revoked_at is not None:
        return "revoked"
    now = datetime.utcnow()
    if row.credential_expires_at <= now:
        return "unauthorized"
    expires_at = row.credential_expires_at
    via_pending = pending_match and not current_match
    if via_pending:
        if _promote(database, int(row.id), presented_hash, now):
            expires_at = now + CREDENTIAL_LIFETIME
        else:
            # Lost the race: another request promoted this credential. Accept only if it did.
            fresh = database(database.ai_sandbox_machines.id == row.id).select().first()
            if fresh is None or not hmac.compare_digest(presented_hash, fresh.credential_hash):
                return "unauthorized"
            if fresh.revoked_at is not None:
                return "revoked"
            expires_at = fresh.credential_expires_at
    _touch_last_seen(database, int(row.id), now)
    return {
        "id": int(row.id),
        "public_id": row.public_id,
        "organization_id": int(row.organization_id),
        "team_id": None if row.team_id is None else int(row.team_id),
        "via_pending": via_pending,
        "credential_expires_at": expires_at.isoformat(),
    }


def require_machine(f: Any) -> Any:
    """Authenticate a machine by its credential and set ``g.machine``.

    ``g.machine`` is a plain mapping of the machine's identity. It never holds a hash, and this
    decorator never sets ``g.user``. Flag off is 503 before anything else.
    """

    @wraps(f)
    async def decorated_function(*args: Any, **kwargs: Any) -> Any:
        parsed = parse_machine_credential(_bearer() or "")
        if parsed is None:
            return _invalid_credential()
        public_id, presented_hash = parsed
        try:
            outcome = await asyncio.to_thread(_authenticate, _db(), public_id, presented_hash)
        except SQLAlchemyError as exc:
            return machine_db_error(exc, "machine auth")
        if outcome == "revoked":
            return jsonify({"error": "Machine revoked"}), 410
        if outcome == "unauthorized":
            return _invalid_credential()
        g.machine = outcome
        return await f(*args, **kwargs)

    return _agent_enabled(decorated_function)


def _claim_and_enroll(
    database: DB,
    token_hash: str,
    fields: dict[str, str],
    now: datetime,
) -> dict[str, str] | None:
    """Spend the enrollment token and insert the machine in one transaction.

    Returns None when the token is not usable. Any failure after the claim rolls the claim back,
    so the token stays unused. The machine takes the token's organisation and team.
    """
    tokens = _table(AISandboxEnrollmentToken)
    machines = _table(AISandboxMachine)
    teams = database.metadata.tables["teams"]
    with database.engine.begin() as conn:
        claim = conn.execute(
            update(tokens)
            .where(
                tokens.c.token_hash == token_hash,
                tokens.c.used_at.is_(None),
                tokens.c.revoked_at.is_(None),
                tokens.c.expires_at > now,
            )
            .values(used_at=now)
        )
        if claim.rowcount != 1:
            return None
        token = conn.execute(
            select(tokens.c.organization_id, tokens.c.team_id).where(
                tokens.c.token_hash == token_hash
            )
        ).one()
        if token.team_id is not None:
            team = conn.execute(
                select(teams.c.id).where(
                    teams.c.id == token.team_id,
                    teams.c.organization_id == token.organization_id,
                )
            ).first()
            if team is None:
                raise _RefusedError(409, "Team is no longer available for enrollment")
        public_id = _new_public_id()
        credential, credential_hash = new_machine_credential(public_id)
        expires_at = now + CREDENTIAL_LIFETIME
        conn.execute(
            insert(machines).values(
                public_id=public_id,
                organization_id=token.organization_id,
                team_id=token.team_id,
                name=fields["name"],
                platform=fields["platform"],
                module_version=fields["module_version"],
                credential_hash=credential_hash,
                pending_credential_hash=None,
                credential_expires_at=expires_at,
                last_seen_at=now,
                created_at=now,
            )
        )
    return {
        "machine_id": public_id,
        "credential": credential,
        "expires_at": expires_at.isoformat(),
    }


@ai_sandbox_agent_bp.route("/enroll", methods=["POST"])
@_agent_enabled
async def enroll() -> tuple:
    """Exchange a single-use enrollment token for a machine and its first credential.

    The body is checked before the token is spent, so a refused body leaves the token unused.
    """
    body = await request.get_json(silent=True)
    if not isinstance(body, dict):
        return bad_field("body")
    try:
        fields = {
            "name": strict_text("name", body.get("name"), 255),
            "platform": strict_text("platform", body.get("platform"), 255),
            "module_version": strict_text("module_version", body.get("module_version"), 255),
        }
    except BadFieldError as exc:
        return bad_field(exc.name)
    token_hash = hash_enrollment_token(_bearer() or "")
    if token_hash is None:
        return _invalid_enrollment()
    try:
        result = await asyncio.to_thread(
            _claim_and_enroll, _db(), token_hash, fields, datetime.utcnow()
        )
    except _RefusedError as exc:
        return jsonify({"error": exc.message}), exc.status
    except SQLAlchemyError as exc:
        return machine_db_error(exc, "enrollment")
    if result is None:
        return _invalid_enrollment()
    return _secret_response(result, 201)


@ai_sandbox_agent_bp.route("/credential/rotate", methods=["POST"])
@require_machine
async def rotate_credential() -> tuple:
    """Issue a pending credential, or confirm a promotion when the caller used the pending one."""
    machine = g.machine
    if machine["via_pending"]:
        return _secret_response(
            {"expires_at": machine["credential_expires_at"], "promoted": True}, 200
        )
    credential, credential_hash = new_machine_credential(machine["public_id"])
    database = _db()
    try:
        stored = await asyncio.to_thread(_store_pending, database, machine["id"], credential_hash)
    except SQLAlchemyError as exc:
        return machine_db_error(exc, "credential rotate")
    if not stored:
        return jsonify({"error": "Machine revoked"}), 410
    expires_at = datetime.utcnow() + CREDENTIAL_LIFETIME
    return _secret_response({"credential": credential, "expires_at": expires_at.isoformat()}, 200)


def _store_pending(database: DB, machine_id: int, credential_hash: str) -> bool:
    """Record a new pending credential hash for a machine that is not revoked."""
    table = _table(AISandboxMachine)
    with database.engine.begin() as conn:
        result = conn.execute(
            update(table)
            .where(table.c.id == machine_id, table.c.revoked_at.is_(None))
            .values(pending_credential_hash=credential_hash)
        )
    return result.rowcount == 1
