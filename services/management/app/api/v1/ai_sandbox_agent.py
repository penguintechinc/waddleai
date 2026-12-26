"""Machine-facing routes: enrollment and credential rotation, plus the ``require_machine`` gate.

Machines never use a user JWT. They enroll once with a single-use enrollment token, then
authenticate every call with their machine credential, ``wasm_<public_id>.<secret>``.

Rotation is two-phase. ``POST /agent/credential/rotate`` authenticated with the current
credential stores a new credential as *pending* and returns it once. The current credential keeps
working. The first request made with the pending credential promotes it atomically, and a rotate
call made with it then issues the next pending credential like any other rotate.

While the AI sandbox flag is off, every route here answers 503 ``feature_disabled`` and writes
nothing. Enrollment decides by the organisation of the token it presents, which it looks up
read-only first. The machine routes decide by the authenticated machine's organisation.
"""

import asyncio
import hmac
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Any

from quart import Blueprint, g, jsonify, request
from sqlalchemy import insert, or_, select, update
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
from ...services.rate_limiter import client_rate_limit_key, get_enroll_rate_limiter
from ._ai_sandbox_common import (
    AI_SANDBOX_FLAG,
    BadFieldError,
    _read_json_object,
    bad_field,
    machine_db_error,
    model_table,
    require_db,
    strict_text,
)

logger = logging.getLogger(__name__)

#: Lifetime of a machine credential, from issue or from promotion.
CREDENTIAL_LIFETIME = timedelta(days=90)

#: ``last_seen_at`` is written at most once per this interval, so an active machine does not
#: cause a write on every request.
LAST_SEEN_INTERVAL = timedelta(minutes=1)

#: Distinct id for the flag check before authentication. The agent has no organisation yet.
_AGENT_FLAG_DISTINCT_ID = "ai-sandbox-agent"
#: The fixed id that keys failed enrollments, so the limit is per client address.
_ENROLL_LIMIT_ID = "enroll"

ai_sandbox_agent_bp = Blueprint("ai_sandbox_agent", __name__, url_prefix="/api/v1/ai-sandbox/agent")


class _RefusedError(Exception):
    """Raised inside a transaction to roll it back and answer ``status`` with ``message``."""

    def __init__(self, status: int, message: str) -> None:
        """Record the status and the fixed message to return."""
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(slots=True, frozen=True)
class _Lookup:
    """A machine row as read for authentication. It holds the hashes, so it stays in this module."""

    id: int
    public_id: str
    organization_id: int
    team_id: int | None
    credential_hash: str
    pending_credential_hash: str | None
    credential_expires_at: datetime
    revoked_at: datetime | None


def _new_public_id() -> str:
    """A fresh machine public id. A module-level seam so tests can force a collision."""
    return new_public_id()


def utc_iso(value: datetime) -> str:
    """An ISO 8601 UTC instant ending in ``Z``. A naive value is UTC, as every stored time is."""
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _secret_response(data: dict[str, Any], status: int) -> tuple[Any, int]:
    """A success envelope that carries a credential. Marked uncacheable."""
    response = jsonify(
        {
            "status": "success",
            "data": data,
            "meta": {"timestamp": utc_iso(datetime.utcnow())},
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response, status


def _invalid_enrollment() -> tuple[Any, int]:
    """The one 401 for every bad enrollment token, so a caller cannot tell which check failed."""
    return jsonify({"error": "Invalid enrollment token"}), 401


def _enroll_failure() -> tuple[Any, int]:
    """The 401 for a failed enrollment, counted against the per-client enrollment limit.

    Every failed claim spends one token of the client's bucket. Once the bucket is empty the
    answer is 429 with ``Retry-After``, so a guessing client is slowed without a secret being
    compared any faster. A valid token never reaches this path, so it is never limited.
    """
    decision = get_enroll_rate_limiter().check(
        client_rate_limit_key(request.remote_addr, _ENROLL_LIMIT_ID)
    )
    if not decision.allowed:
        response = jsonify({"error": "Too many failed enrollment attempts"})
        response.headers["Retry-After"] = str(decision.retry_after_seconds)
        return response, 429
    return _invalid_enrollment()


def _invalid_credential() -> tuple[Any, int]:
    """The one 401 for every bad machine credential."""
    return jsonify({"error": "Invalid machine credential"}), 401


def _machine_revoked() -> tuple[Any, int]:
    """The 410 for a correct credential whose machine has been revoked."""
    return jsonify({"error": "Machine revoked"}), 410


def _bearer() -> str | None:
    """The bearer value of the Authorization header, or None when it is absent or not bearer."""
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    if scheme != "Bearer" or not value.strip():
        return None
    return value.strip()


async def _flag_enabled(distinct_id: str) -> bool:
    """The AI sandbox flag for one distinct id. Off is the default."""
    return await asyncio.to_thread(
        is_feature_enabled,
        AI_SANDBOX_FLAG,
        distinct_id=distinct_id,
        default=False,
    )


def _feature_disabled() -> tuple[Any, int]:
    """The 503 every agent route answers while the flag is off."""
    return jsonify({"error": "feature_disabled"}), 503


def _promote(database: Any, machine_id: int, presented_hash: str, now: datetime) -> bool:
    """Make the pending credential current in one conditional write.

    The WHERE clause names the pending hash, so of two racing requests only one can change the row.
    """
    table = model_table(AISandboxMachine)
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


def _touch_last_seen(database: Any, machine_id: int, now: datetime) -> None:
    """Write ``last_seen_at`` only when it is missing or older than ``LAST_SEEN_INTERVAL``."""
    table = model_table(AISandboxMachine)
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


def _lookup(database: Any, public_id: str, presented_hash: str) -> tuple[str, _Lookup | None]:
    """Read-only first step of authentication.

    Returns ``("unauthorized", None)`` for a wrong or unknown secret, ``("revoked", row)`` for a
    correct secret on a revoked machine, ``("expired", row)`` for a correct secret whose credential
    has expired, and ``("ok", row)`` otherwise. A wrong secret is always ``unauthorized``, even on a
    revoked machine, so only a correct secret identifies an organisation. Nothing is written.
    Synchronous: call it through ``asyncio.to_thread``.
    """
    raw = database(database.ai_sandbox_machines.public_id == public_id).select().first()
    if raw is None:
        return "unauthorized", None
    row = _Lookup(
        id=int(raw.id),
        public_id=raw.public_id,
        organization_id=int(raw.organization_id),
        team_id=None if raw.team_id is None else int(raw.team_id),
        credential_hash=raw.credential_hash,
        pending_credential_hash=raw.pending_credential_hash,
        credential_expires_at=raw.credential_expires_at,
        revoked_at=raw.revoked_at,
    )
    matches_current = hmac.compare_digest(presented_hash, row.credential_hash)
    matches_pending = row.pending_credential_hash is not None and hmac.compare_digest(
        presented_hash, row.pending_credential_hash
    )
    if not (matches_current or matches_pending):
        return "unauthorized", None
    if row.revoked_at is not None:
        return "revoked", row
    if row.credential_expires_at <= datetime.utcnow():
        return "expired", row
    return "ok", row


def _commit_auth(database: Any, row: _Lookup, presented_hash: str) -> dict[str, Any] | str:
    """Second step of authentication: promote if needed, then re-check the fresh row.

    Re-reading after any promotion makes the result depend only on what is stored now, so a
    racing winner, a revoke that lands in between, or a superseded credential each give the
    right answer. Returns the machine context, or ``"unauthorized"`` or ``"revoked"``.
    """
    now = datetime.utcnow()
    via_pending = row.pending_credential_hash is not None and hmac.compare_digest(
        presented_hash, row.pending_credential_hash
    )
    if via_pending and not hmac.compare_digest(presented_hash, row.credential_hash):
        _promote(database, row.id, presented_hash, now)
    fresh = database(database.ai_sandbox_machines.id == row.id).select().first()
    if fresh is None:
        return "unauthorized"
    matches_current = hmac.compare_digest(presented_hash, fresh.credential_hash)
    matches_pending = fresh.pending_credential_hash is not None and hmac.compare_digest(
        presented_hash, fresh.pending_credential_hash
    )
    if not (matches_current or matches_pending):
        return "unauthorized"
    if fresh.revoked_at is not None:
        return "revoked"
    if fresh.credential_expires_at <= now:
        return "unauthorized"
    _touch_last_seen(database, row.id, now)
    return {
        "id": int(fresh.id),
        "public_id": fresh.public_id,
        "organization_id": int(fresh.organization_id),
        "team_id": None if fresh.team_id is None else int(fresh.team_id),
        "credential_expires_at": utc_iso(fresh.credential_expires_at),
    }


async def _refuse_unresolved(refusal: Any) -> tuple:
    """Answer for a request that resolved no organisation.

    The constant agent id decides: off gives 503 ``feature_disabled``, on gives the refusal.
    """
    if not await _flag_enabled(_AGENT_FLAG_DISTINCT_ID):
        return _feature_disabled()
    return refusal()


def _known_token_org(database: Any, token_hash: str) -> int | None:
    """Read-only: the organisation of a stored enrollment token in any state, else None.

    A used, revoked or expired token still identifies its organisation, so that organisation's
    flag decides its answer. Only an unknown token resolves nothing. Usability is not checked
    here: the claim in ``_claim_and_enroll`` makes that decision with its own WHERE clause.
    """
    tokens = model_table(AISandboxEnrollmentToken)
    with database.engine.connect() as conn:
        row = conn.execute(
            select(tokens.c.organization_id).where(tokens.c.token_hash == token_hash)
        ).first()
    return None if row is None else int(row.organization_id)


def require_machine(f: Any) -> Any:
    """Authenticate a machine by its credential, then set ``g.machine``.

    ``g.machine`` is a plain mapping of the machine's identity. It never holds a hash, and this
    decorator never sets ``g.user``. The presented hash is kept on ``g`` as a private attribute
    that only the rotate route reads; no other route receives it.

    Order: a read-only lookup of the credential. A correct credential identifies its organisation
    even when it is revoked or expired, and that organisation's flag decides, with 503 before any
    write. A wrong secret or unknown id resolves nothing, so the constant agent id decides. Then
    410 for a revoked machine, 401 for an expired one, otherwise promotion and the final read.
    """

    @wraps(f)
    async def decorated_function(*args: Any, **kwargs: Any) -> Any:
        parsed = parse_machine_credential(_bearer() or "")
        if parsed is None:
            return await _refuse_unresolved(_invalid_credential)
        public_id, presented_hash = parsed
        database = require_db(db)
        try:
            outcome, row = await asyncio.to_thread(_lookup, database, public_id, presented_hash)
        except SQLAlchemyError as exc:
            return machine_db_error(exc, "machine auth")
        if row is None:
            return await _refuse_unresolved(_invalid_credential)
        if not await _flag_enabled(str(row.organization_id)):
            return _feature_disabled()
        if outcome == "revoked":
            return _machine_revoked()
        if outcome == "expired":
            return _invalid_credential()
        try:
            machine = await asyncio.to_thread(_commit_auth, database, row, presented_hash)
        except SQLAlchemyError as exc:
            return machine_db_error(exc, "machine auth")
        if machine == "revoked":
            return _machine_revoked()
        if machine == "unauthorized":
            return _invalid_credential()
        g.machine = machine
        g._presented_credential_hash = presented_hash
        return await f(*args, **kwargs)

    return decorated_function


def _token_claimable(database: Any, token_hash: str, now: datetime) -> bool:
    """Read-only: True when the stored token is unused, unrevoked and not yet expired.

    It decides whether the body is read at all.

    Mirrors the WHERE clause of ``_claim_and_enroll``. It only decides which answer a bad body
    gets, so a race with a concurrent claim is harmless: the claim itself still decides.
    """
    tokens = model_table(AISandboxEnrollmentToken)
    with database.engine.connect() as conn:
        row = conn.execute(
            select(tokens.c.id).where(
                tokens.c.token_hash == token_hash,
                tokens.c.used_at.is_(None),
                tokens.c.revoked_at.is_(None),
                tokens.c.expires_at > now,
            )
        ).first()
    return row is not None


def _claim_and_enroll(
    database: Any,
    token_hash: str,
    fields: dict[str, str],
    now: datetime,
) -> dict[str, str] | None:
    """Spend the enrollment token and insert the machine in one transaction.

    Returns None when the token is not usable. Any failure after the claim rolls the claim back,
    so the token stays unused. The machine takes the token's organisation and team.
    """
    tokens = model_table(AISandboxEnrollmentToken)
    machines = model_table(AISandboxMachine)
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
        "expires_at": utc_iso(expires_at),
    }


@ai_sandbox_agent_bp.route("/enroll", methods=["POST"])
async def enroll() -> tuple:
    """Exchange a single-use enrollment token for a machine and its first credential.

    Order: a read-only lookup of the token. A stored token identifies its organisation in any
    state (used, revoked, expired), and that organisation's flag decides; an unknown or malformed
    token falls back to the constant agent id. Off gives 503 with nothing written and the token
    untouched. Then the body is checked, so a bad body is 400 only while the flag is on. A token
    that cannot be claimed is the uniform 401. The claim takes its own timestamp and remains one
    conditional transaction.
    """
    database = require_db(db)
    token_hash = hash_enrollment_token(_bearer() or "")
    try:
        org_id = (
            await asyncio.to_thread(_known_token_org, database, token_hash)
            if token_hash is not None
            else None
        )
    except SQLAlchemyError as exc:
        return machine_db_error(exc, "enrollment")
    flag_id = str(org_id) if org_id is not None else _AGENT_FLAG_DISTINCT_ID
    if not await _flag_enabled(flag_id):
        return _feature_disabled()
    if token_hash is None or org_id is None:
        return _enroll_failure()
    # Decided before the body is read, so no body (bad or over-cap) from a spent, expired or
    # revoked token escapes the limit.
    try:
        claimable = await asyncio.to_thread(
            _token_claimable, database, token_hash, datetime.utcnow()
        )
    except SQLAlchemyError as exc:
        return machine_db_error(exc, "enrollment")
    if not claimable:
        return _enroll_failure()
    body, refusal = await _read_json_object()
    fields: dict[str, str] = {}
    if body is not None:
        try:
            fields = {
                "name": strict_text("name", body.get("name"), 255),
                "platform": strict_text("platform", body.get("platform"), 255),
                "module_version": strict_text("module_version", body.get("module_version"), 255),
            }
        except BadFieldError as exc:
            refusal = bad_field(exc.name)
    if refusal is not None:
        return refusal
    try:
        result = await asyncio.to_thread(
            _claim_and_enroll, database, token_hash, fields, datetime.utcnow()
        )
    except _RefusedError as exc:
        return jsonify({"error": exc.message}), exc.status
    except SQLAlchemyError as exc:
        return machine_db_error(exc, "enrollment")
    if result is None:
        return _enroll_failure()
    g.audit_organization_id = org_id
    return _secret_response(result, 201)


@ai_sandbox_agent_bp.route("/credential/rotate", methods=["POST"])
@require_machine
async def rotate_credential() -> tuple:
    """Issue a pending credential. The presented credential is the one that must still be current.

    A caller that presented its pending credential has just promoted it, so this call stores the
    next pending credential as well. ``activate_by`` is the current credential's expiry, after
    which an unused pending credential is refused.
    """
    machine = g.machine
    presented_hash: str = g._presented_credential_hash
    credential, credential_hash = new_machine_credential(machine["public_id"])
    try:
        stored = await asyncio.to_thread(
            _store_pending, require_db(db), machine["id"], presented_hash, credential_hash
        )
    except SQLAlchemyError as exc:
        return machine_db_error(exc, "credential rotate")
    if stored == "revoked":
        return _machine_revoked()
    if stored == "superseded":
        return _invalid_credential()
    expires_at = datetime.utcnow() + CREDENTIAL_LIFETIME
    return _secret_response(
        {
            "credential": credential,
            "expires_at": utc_iso(expires_at),
            "activate_by": machine["credential_expires_at"],
        },
        200,
    )


def _store_pending(
    database: Any, machine_id: int, presented_hash: str, credential_hash: str
) -> str:
    """Record a pending credential hash, only while the presented credential is still current.

    Returns ``"stored"``, ``"revoked"`` or ``"superseded"``. The WHERE clause names the presented
    hash, so a credential that a promotion has replaced cannot mint a new pending one. The
    re-read runs in the same transaction, so the answer matches the state that refused the write.
    """
    table = model_table(AISandboxMachine)
    with database.engine.begin() as conn:
        result = conn.execute(
            update(table)
            .where(
                table.c.id == machine_id,
                table.c.revoked_at.is_(None),
                table.c.credential_hash == presented_hash,
            )
            .values(pending_credential_hash=credential_hash)
        )
        if result.rowcount == 1:
            return "stored"
        state = conn.execute(select(table.c.revoked_at).where(table.c.id == machine_id)).first()
    if state is not None and state.revoked_at is not None:
        return "revoked"
    return "superseded"
