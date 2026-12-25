"""WaddleAI Management API v1 - AI sandbox policies (stage 1).

Policies are JSON documents at three scopes: ``global``, ``org:<id>`` and ``team:<id>``. A lower
scope may only tighten the policy above it. Each write runs in one transaction that also appends
a revision row, so a policy and its history never disagree. A delete writes a tombstone revision
and removes the policy row; recreating the scope starts again at revision 1.

Access: ``ai_sandbox:read`` reads, ``ai_sandbox_policy:write`` writes. Non-admins are confined to
their own organisation. A global write needs the platform-wide ``ai_sandbox:admin`` scope.
Missing and forbidden rows answer the same 404, so the API does not reveal other tenants' ids.
Documents hold secret *names* only. They are never echoed in validation errors or logged.
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from penguin_dal.db import DB
from quart import Blueprint, jsonify
from quart_schema import validate_request
from sqlalchemy import Table, delete, insert, select, update
from sqlalchemy.exc import SQLAlchemyError

from shared.ai_sandbox import (
    PolicyError,
    effective_document,
    merge_policies,
    parse_policy,
    policy_etag,
)
from shared.auth.permissions import Permission

from ...extensions import db
from ...models_ai_sandbox import AISandboxPolicy, AISandboxPolicyRevision
from ._ai_sandbox_common import (
    GLOBAL_SCOPE_KEY,
    MAX_ERROR_FIELD_CHARS,
    MAX_INT32,
    BadFieldError,
    NoOrganisationError,
    StoredPolicyError,
    caller_id,
    classify_db_error,
    is_platform_admin,
    limit_policy_body,
    load_keyed_layers,
    org_filter,
    org_scope_key,
    query_int,
    require_ai_sandbox_enabled,
    row_document,
    strict_int,
    team_scope_key,
    unset_fields,
)
from ._pagination import PageRequest
from .auth import require_auth, require_scope

logger = logging.getLogger(__name__)

_NOT_FOUND = ({"error": "Not found"}, 404)
_SCOPE_TYPES = ("global", "org", "team")
_INVALID_FIELD = "Invalid request field"

ai_sandbox_bp = Blueprint("ai_sandbox", __name__, url_prefix="/api/v1/ai-sandbox")


@ai_sandbox_bp.errorhandler(NoOrganisationError)
async def _no_organisation(_exc: NoOrganisationError) -> tuple:
    """A non-admin with no organisation is refused, with the same 403 the routes use."""
    return jsonify({"error": "Forbidden"}), 403


@ai_sandbox_bp.errorhandler(StoredPolicyError)
async def _stored_policy_invalid(_exc: StoredPolicyError) -> tuple:
    """A stored document no longer parses. The layer is never skipped, so the read fails."""
    return jsonify({"error": "stored_policy_invalid"}), 500


def _forbidden() -> tuple[dict[str, str], int]:
    """A 403 for a caller who lacks the platform-wide right the route needs."""
    return {"error": "Forbidden"}, 403


def _bad_field(name: str) -> tuple:
    """A fixed 400 naming one refused field. The submitted value is never echoed."""
    return jsonify({"error": _INVALID_FIELD, "field": name}), 400


def _db() -> DB:
    """Return the process-wide penguin-dal handle, narrowed away from ``None``.

    ``extensions.db`` is declared ``DB | None`` because it starts unset before ``init_db()``
    runs at startup. Every route below runs after that point (same pattern as
    ``security_policies``).
    """
    if db is None:
        raise RuntimeError("database not initialized")
    return db


@dataclass(slots=True)
class PolicyWriteRequest:
    """Body of ``PUT /policies``.

    ``document`` is typed ``Any`` on purpose: a wrong shape must reach ``parse_policy`` and
    come back as a field-level 400, not as a schema error that could echo the submitted value.
    """

    scope_type: str
    document: Any
    organization_id: Any = None
    team_id: Any = None
    expected_revision: Any = None


def _iso(value: datetime | None) -> str | None:
    """Render a timestamp as ISO 8601, or None when unset."""
    return value.isoformat() if value is not None else None


def _policy_out(row: Any) -> dict[str, Any]:
    """The public shape of one policy row."""
    return {
        "id": int(row.id),
        "scope_type": row.scope_type,
        "scope_key": row.scope_key,
        "organization_id": row.organization_id,
        "team_id": row.team_id,
        "revision": int(row.revision),
        "document": row_document(row),
        "updated_by": row.updated_by,
        "updated_at": _iso(row.updated_at),
    }


def _revision_out(row: Any) -> dict[str, Any]:
    """The public shape of one revision row. ``document`` is null on a delete tombstone."""
    document = row.document
    if isinstance(document, str):
        document = json.loads(document)
    return {
        "id": int(row.id),
        "policy_id": int(row.policy_id),
        "revision": int(row.revision),
        "scope_key": row.scope_key,
        "organization_id": row.organization_id,
        "document": document,
        "deleted": bool(row.deleted),
        "changed_by": row.changed_by,
        "created_at": _iso(row.created_at),
    }


def _team_in_org(database: DB, team_id: int, org_id: int) -> bool:
    """True when ``team_id`` exists and belongs to ``org_id``."""
    team = database(database.teams.id == team_id).select().first()
    return team is not None and team.organization_id == org_id


def _scope_mismatch(scope_type: str, body_org: int | None, body_team: int | None) -> str | None:
    """The name of the scope field that disagrees with ``scope_type``, or None when they agree.

    A global policy takes neither id, an org policy takes no team, and a team policy needs one.
    """
    if scope_type == "global":
        if body_org is not None:
            return "organization_id"
        if body_team is not None:
            return "team_id"
    elif scope_type == "org":
        if body_team is not None:
            return "team_id"
    elif body_team is None:
        return "team_id"
    return None


def _org_exists(database: DB, org_id: int) -> bool:
    """True when the organisation row exists."""
    return database(database.organizations.id == org_id).select().first() is not None


class _RowView:
    """Attribute view over a SQLAlchemy mapping, so one shape serves both read paths."""

    def __init__(self, mapping: Any) -> None:
        """Keep the mapping; attribute reads fall through to it."""
        self._m = mapping

    def __getattr__(self, name: str) -> Any:
        """Return the named column."""
        return self._m[name]


def _write_policy(
    database: DB,
    *,
    scope_type: str,
    scope_key: str,
    organization_id: int | None,
    team_id: int | None,
    document: dict[str, Any],
    expected_revision: int | None,
    actor: int | None,
) -> tuple[int, dict[str, Any] | None]:
    """Create or update one policy and append its revision, in one transaction.

    Returns ``(status, policy)``. ``status`` is 201 (created), 200 (updated) or 409 (the
    expected revision is stale, or a concurrent writer got there first). A failed write rolls
    back fully, so the policy and its history never disagree. Synchronous: run it in a thread.
    """
    policies = _table(AISandboxPolicy)
    revisions = _table(AISandboxPolicyRevision)
    now = datetime.utcnow()
    with database.engine.begin() as conn:
        existing = (
            conn.execute(select(policies).where(policies.c.scope_key == scope_key))
            .mappings()
            .first()
        )
        if existing is None:
            if expected_revision not in (None, 0):
                return 409, None
            result = conn.execute(
                insert(policies).values(
                    scope_type=scope_type,
                    scope_key=scope_key,
                    organization_id=organization_id,
                    team_id=team_id,
                    document=document,
                    revision=1,
                    updated_by=actor,
                    created_at=now,
                    updated_at=now,
                )
            )
            policy_id = int(result.inserted_primary_key[0])
            revision = 1
            status = 201
        else:
            expected = existing["revision"] if expected_revision is None else expected_revision
            if expected != existing["revision"]:
                return 409, None
            policy_id = int(existing["id"])
            revision = int(existing["revision"]) + 1
            result = conn.execute(
                update(policies)
                .where(policies.c.id == policy_id, policies.c.revision == expected)
                .values(document=document, revision=revision, updated_by=actor, updated_at=now)
            )
            if result.rowcount != 1:
                return 409, None
            status = 200
        conn.execute(
            insert(revisions).values(
                policy_id=policy_id,
                organization_id=organization_id,
                scope_key=scope_key,
                revision=revision,
                document=document,
                deleted=False,
                changed_by=actor,
                created_at=now,
            )
        )
        row = conn.execute(select(policies).where(policies.c.id == policy_id)).mappings().first()
    return status, _policy_out(_RowView(row))


def _delete_policy(database: DB, row: Any, actor: int | None) -> bool:
    """Remove a policy and record its tombstone, in one transaction.

    The delete is conditional on the revision just read. Returns False when that revision
    moved on, so the caller can answer 409. Synchronous: run it in a thread.
    """
    policies = _table(AISandboxPolicy)
    revisions = _table(AISandboxPolicyRevision)
    with database.engine.begin() as conn:
        result = conn.execute(
            delete(policies).where(policies.c.id == row.id, policies.c.revision == row.revision)
        )
        if result.rowcount != 1:
            return False
        conn.execute(
            insert(revisions).values(
                policy_id=int(row.id),
                organization_id=row.organization_id,
                scope_key=row.scope_key,
                revision=int(row.revision) + 1,
                document=None,
                deleted=True,
                changed_by=actor,
                created_at=datetime.utcnow(),
            )
        )
    return True


def _table(model: type) -> Table:
    """The SQLAlchemy ``Table`` behind a model, typed for Core statements."""
    return cast(Table, model.__table__)  # type: ignore[attr-defined]


def _scoped_policy_query(database: DB, org_id: int) -> Any:
    """Query for the policies a non-admin in ``org_id`` may read: their org's, plus global."""
    table = database.ai_sandbox_policies
    return (table.organization_id == org_id) | (table.scope_key == GLOBAL_SCOPE_KEY)


@ai_sandbox_bp.route("/policies", methods=["GET"])
@require_auth
@require_scope(Permission.AI_SANDBOX_READ)
@require_ai_sandbox_enabled
async def list_policies() -> tuple:
    """List the policies the caller may read, paginated. Admins see every organisation."""
    database = _db()
    org_id = org_filter()
    table = database.ai_sandbox_policies
    query = table.id > 0 if org_id is None else _scoped_policy_query(database, org_id)
    page = PageRequest.from_request()

    def _read() -> tuple[int, list[Any]]:
        total = database(query).count()
        rows = list(database(query).select(limitby=page.limitby, orderby=table.id))
        return total, rows

    total, rows = await asyncio.to_thread(_read)
    return (
        jsonify(
            {
                "status": "success",
                "data": [_policy_out(r) for r in rows],
                "meta": {
                    "total": total,
                    "timestamp": datetime.utcnow().isoformat(),
                    **page.meta(total),
                },
            }
        ),
        200,
    )


@ai_sandbox_bp.route("/policies", methods=["PUT"])
@require_auth
@require_scope(Permission.AI_SANDBOX_POLICY_WRITE)
@require_ai_sandbox_enabled
@limit_policy_body
@validate_request(PolicyWriteRequest)
async def put_policy(data: PolicyWriteRequest) -> tuple:
    """Create or update the policy at one scope. 201 on create, 200 on update, 409 when stale."""
    database = _db()
    if data.scope_type not in _SCOPE_TYPES:
        return jsonify(
            {"error": "scope_type must be global, org or team", "field": "scope_type"}
        ), 400
    try:
        body_org = strict_int("organization_id", data.organization_id, 1)
        body_team = strict_int("team_id", data.team_id, 1)
        expected_revision = strict_int("expected_revision", data.expected_revision, 0)
    except BadFieldError as exc:
        return _bad_field(exc.name)

    # Scope fields must match the scope type. A mismatch is refused, never silently applied.
    mismatch = _scope_mismatch(data.scope_type, body_org, body_team)
    if mismatch is not None:
        return _bad_field(mismatch)

    try:
        await asyncio.to_thread(parse_policy, data.document)
    except PolicyError as exc:
        return (
            jsonify(
                {
                    "error": "Invalid policy document",
                    "field": exc.path[:MAX_ERROR_FIELD_CHARS],
                }
            ),
            400,
        )

    admin = is_platform_admin()
    team_id: int | None = None
    if data.scope_type == "global":
        if not admin:
            return _forbidden()
        org_id = None
        scope_key = GLOBAL_SCOPE_KEY
    else:
        # A non-admin's organisation always comes from the token; any body value is ignored.
        org_id = body_org if admin else org_filter()
        if org_id is None:
            return jsonify({"error": "organization_id is required"}), 400
        if data.scope_type == "org":
            scope_key = org_scope_key(org_id)
            exists = await asyncio.to_thread(_org_exists, database, org_id)
            if not exists:
                return _NOT_FOUND
        else:
            # _scope_mismatch already refused a team scope without team_id, so this id is set.
            team_id = cast(int, body_team)
            scope_key = team_scope_key(team_id)
            in_org = await asyncio.to_thread(_team_in_org, database, team_id, org_id)
            if not in_org:
                return _NOT_FOUND

    try:
        status, policy = await asyncio.to_thread(
            _write_policy,
            database,
            scope_type=data.scope_type,
            scope_key=scope_key,
            organization_id=org_id,
            team_id=team_id,
            document=data.document,
            expected_revision=expected_revision,
            actor=caller_id(),
        )
    except SQLAlchemyError as exc:
        status, message = classify_db_error(exc, "policy write")
        return jsonify({"error": message}), status

    if status == 409 or policy is None:
        return jsonify({"error": "Revision conflict; reload the policy and retry"}), 409
    action = "created" if status == 201 else "updated"
    return (
        jsonify(
            {
                "status": "success",
                "data": policy,
                "meta": {"action": action, "timestamp": datetime.utcnow().isoformat()},
            }
        ),
        status,
    )


@ai_sandbox_bp.route("/policies/<int:policy_id>", methods=["DELETE"])
@require_auth
@require_scope(Permission.AI_SANDBOX_POLICY_WRITE)
@require_ai_sandbox_enabled
async def delete_policy(policy_id: int) -> tuple:
    """Delete one policy, keeping its history. Missing and foreign policies both answer 404."""
    database = _db()
    if not 1 <= policy_id <= MAX_INT32:
        return _NOT_FOUND
    admin = is_platform_admin()
    org_id = org_filter()
    table = database.ai_sandbox_policies
    row = await asyncio.to_thread(lambda: database(table.id == policy_id).select().first())
    if row is None:
        return _NOT_FOUND
    if not admin:
        if row.scope_key == GLOBAL_SCOPE_KEY:
            return _forbidden()
        if row.organization_id != org_id:
            return _NOT_FOUND
    try:
        deleted = await asyncio.to_thread(_delete_policy, database, row, caller_id())
    except SQLAlchemyError as exc:
        status, message = classify_db_error(exc, "policy delete")
        return jsonify({"error": message}), status
    if not deleted:
        return jsonify({"error": "Revision conflict; reload the policy and retry"}), 409
    return (
        jsonify(
            {
                "status": "success",
                "data": {"id": policy_id},
                "meta": {"action": "deleted", "timestamp": datetime.utcnow().isoformat()},
            }
        ),
        200,
    )


@ai_sandbox_bp.route("/policies/<int:policy_id>/revisions", methods=["GET"])
@require_auth
@require_scope(Permission.AI_SANDBOX_READ)
@require_ai_sandbox_enabled
async def list_revisions(policy_id: int) -> tuple:
    """List a policy's revisions, newest first.

    Visibility is decided per revision row by its own ``organization_id``. Admins see all
    rows. Other callers see their organisation's rows and the global rows. An unknown or
    forbidden id answers the same 404.
    """
    database = _db()
    if not 1 <= policy_id <= MAX_INT32:
        return _NOT_FOUND
    org_id = org_filter()
    table = database.ai_sandbox_policy_revisions
    query = table.policy_id == policy_id
    if org_id is not None:
        query = query & ((table.organization_id == org_id) | (table.scope_key == GLOBAL_SCOPE_KEY))
    page = PageRequest.from_request()

    def _read() -> tuple[int, list[Any]]:
        total = database(query).count()
        if total == 0:
            return 0, []
        rows = list(database(query).select(limitby=page.limitby, orderby=~table.id))
        return total, rows

    total, rows = await asyncio.to_thread(_read)
    if total == 0:
        return _NOT_FOUND
    return (
        jsonify(
            {
                "status": "success",
                "data": [_revision_out(r) for r in rows],
                "meta": {
                    "total": total,
                    "timestamp": datetime.utcnow().isoformat(),
                    **page.meta(total),
                },
            }
        ),
        200,
    )


@ai_sandbox_bp.route("/policies/effective", methods=["GET"])
@require_auth
@require_scope(Permission.AI_SANDBOX_READ)
@require_ai_sandbox_enabled
async def effective_policy() -> tuple:
    """The merged policy for an organisation, optionally narrowed to a team.

    Non-admins are confined to their token's organisation. Admins must pass
    ``organization_id``. ``unset_fields`` lists the fields that neither the global nor the org
    layer sets.
    """
    database = _db()
    admin = is_platform_admin()
    try:
        team_id = query_int("team_id", 1)
        if admin:
            # Admins name the organisation. A non-admin's organisation is the token's, and any
            # organization_id in the query is ignored.
            org_id = query_int("organization_id", 1)
        else:
            org_id = org_filter()
    except BadFieldError as exc:
        return _bad_field(exc.name)
    if org_id is None:
        return jsonify({"error": "organization_id is required"}), 400
    org: int = org_id

    def _build() -> dict[str, Any] | None:
        """Resolve tenancy, then parse, merge and hash. Runs off the event loop."""
        if admin and not _org_exists(database, org):
            return None
        if team_id is not None and not _team_in_org(database, team_id, org):
            return None
        keyed = load_keyed_layers(database, org, team_id)
        layers = [policy for _, policy in keyed]
        org_keys = {GLOBAL_SCOPE_KEY, org_scope_key(org)}
        org_layers = [policy for key, policy in keyed if key in org_keys]
        document = effective_document(merge_policies(layers))
        return {
            "document": document,
            "etag": policy_etag(document),
            "unset_fields": unset_fields(org_layers),
        }

    data = await asyncio.to_thread(_build)
    if data is None:
        return _NOT_FOUND
    return (
        jsonify(
            {
                "status": "success",
                "data": data,
                "meta": {"timestamp": datetime.utcnow().isoformat()},
            }
        ),
        200,
    )
