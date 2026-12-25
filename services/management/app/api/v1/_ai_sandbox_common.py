"""Shared helpers for the AI sandbox policy API: flag gate, body limit, tenancy and layer loading.

The policy routes in ``ai_sandbox_policies`` import from here. Nothing in this module writes to
the database; the write path lives beside the routes so that each transaction is visible in one
place.
"""

import asyncio
import json
import logging
import re
import traceback
import uuid
from collections.abc import Callable
from datetime import datetime
from functools import wraps
from typing import Any, cast

from penguin_dal.db import DB
from quart import g, jsonify, request
from sqlalchemy import Table, select
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError

from shared.ai_sandbox import PolicyError, SandboxPolicy, parse_policy
from shared.auth.permissions import Permission
from shared.utils.feature_flags import is_feature_enabled

from ...models_ai_sandbox import AISandboxMachine


def ok_response(
    data: Any, status: int = 200, meta: dict[str, Any] | None = None
) -> tuple[Any, int]:
    """A success envelope ``{status, data, meta}``, with a timestamp in ``meta``."""
    body_meta = {"timestamp": datetime.utcnow().isoformat(), **(meta or {})}
    return jsonify({"status": "success", "data": data, "meta": body_meta}), status


logger = logging.getLogger(__name__)

#: Feature flag gating the whole AI sandbox API. Default OFF: every route answers 404 while off.
AI_SANDBOX_FLAG = "waddleai.ai_sandbox"

#: Largest accepted id or revision, the signed 32-bit range. Ids are 1..MAX_INT32, revisions 0..MAX.
MAX_INT32 = 2**31 - 1

_DIGITS_RE = re.compile(r"[0-9]{1,10}")


class BadFieldError(ValueError):
    """A request integer is not a strict in-range integer. Carries our field name, not the value."""

    def __init__(self, name: str) -> None:
        """Record which field was refused."""
        super().__init__(name)
        self.name = name


def strict_int(name: str, value: object, low: int) -> int | None:
    """A body value as a strict integer in ``low..MAX_INT32``, or None when absent.

    Booleans, strings, floats and out-of-range values raise ``BadFieldError``. Nothing is coerced.
    """
    if value is None:
        return None
    if type(value) is not int or not low <= value <= MAX_INT32:
        raise BadFieldError(name)
    return value


def query_int(name: str, low: int) -> int | None:
    """A query-string integer as a strict value in ``low..MAX_INT32``, or None when absent."""
    raw = request.args.get(name)
    if raw is None or raw == "":
        return None
    if not _DIGITS_RE.fullmatch(raw):
        raise BadFieldError(name)
    value = int(raw)
    if not low <= value <= MAX_INT32:
        raise BadFieldError(name)
    return value


#: Largest accepted policy request body. Checked before validation, so an oversized body is 413.
MAX_POLICY_BODY_BYTES = 300 * 1024

#: The longest ``field`` a validation error may return, so no path can be echoed unbounded.
MAX_ERROR_FIELD_CHARS = 200

_INVALID_FIELD = "Invalid request field"

GLOBAL_SCOPE_KEY = "global"

#: Dotted name of each settable policy field, with its attribute on ``SandboxPolicy``.
_FIELD_PATHS: tuple[tuple[str, str], ...] = (
    ("network.endpoints", "endpoints"),
    ("filesystem.read_only", "read_only"),
    ("filesystem.read_write", "read_write"),
    ("filesystem.deny", "deny"),
    ("env.pass_through", "env_pass_through"),
    ("credentials", "credentials"),
    ("mcp_servers", "mcp_servers"),
    ("resources.cpus", "cpus"),
    ("resources.mem_mib", "mem_mib"),
    ("resources.pids_max", "pids_max"),
    ("resources.nofile", "nofile"),
)


def org_scope_key(org_id: int) -> str:
    """The scope key of an organisation's policy, ``org:<id>``."""
    return f"org:{org_id}"


def team_scope_key(team_id: int) -> str:
    """The scope key of a team's policy, ``team:<id>``."""
    return f"team:{team_id}"


def is_platform_admin() -> bool:
    """True when the caller's token carries the platform-wide ``ai_sandbox:admin`` scope."""
    return Permission.AI_SANDBOX_ADMIN.value in set(g.user.get("scope") or [])


def token_org_id() -> int | None:
    """The organisation the caller's token belongs to, or None when it carries none."""
    value = g.user.get("organization_id")
    return int(value) if value is not None else None


def caller_id() -> int | None:
    """The authenticated caller's user id, or None when the token carries none."""
    value = g.user.get("user_id") or g.user.get("id")
    return int(value) if value is not None else None


def require_ai_sandbox_enabled(f: Callable[..., Any]) -> Callable[..., Any]:
    """Answer 404 while ``waddleai.ai_sandbox`` is off, so the API does not reveal itself.

    Sits below the scope check, so an unauthenticated or unauthorised caller still gets 401 or
    403 and only an authorised caller learns that the flag is off.
    """

    @wraps(f)
    async def decorated_function(*args: Any, **kwargs: Any) -> Any:
        org_id = g.user.get("organization_id")
        enabled = await asyncio.to_thread(
            is_feature_enabled,
            AI_SANDBOX_FLAG,
            distinct_id=str(org_id),
            default=False,
        )
        if not enabled:
            return jsonify({"error": "Not found"}), 404
        return await f(*args, **kwargs)

    return decorated_function


def limit_policy_body(f: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse a body over ``MAX_POLICY_BODY_BYTES`` with 413, before ``validate_request`` reads it.

    Must wrap the validator, not sit inside it, so the size is judged on the raw bytes.
    """

    @wraps(f)
    async def decorated_function(*args: Any, **kwargs: Any) -> Any:
        body = await request.get_data(cache=True)
        if len(body) > MAX_POLICY_BODY_BYTES:
            return jsonify({"error": "Request body too large"}), 413
        return await f(*args, **kwargs)

    return decorated_function


def row_document(row: Any) -> dict[str, Any]:
    """The stored JSON document of a policy row, decoded if the driver returned text."""
    document = row.document
    if isinstance(document, str):
        document = json.loads(document)
    return document


def find_policy(database: DB, scope_key: str) -> Any | None:
    """The policy row at ``scope_key``, or None when that scope has no policy."""
    table = database.ai_sandbox_policies
    return database(table.scope_key == scope_key).select().first()


class StoredPolicyError(Exception):
    """A stored policy document no longer parses. Never skipped: the caller answers 500.

    ``scope_key`` names the row and ``path`` is the dotted location of the bad value. The
    document itself is never carried on the exception, so it cannot leak into a log or response.
    """

    def __init__(self, scope_key: str, path: str) -> None:
        """Record the scope and the field path of the bad value."""
        super().__init__("stored ai sandbox policy is invalid")
        self.scope_key = scope_key
        self.path = path[:MAX_ERROR_FIELD_CHARS]


class NoOrganisationError(Exception):
    """A non-admin caller whose token carries no organisation. Answered as 403."""


def org_filter() -> int | None:
    """The org a read or write is confined to: the caller's org, or None for a platform admin.

    A non-admin without an organisation raises ``NoOrganisationError`` here, so None can only
    ever mean "platform admin, no filter".
    """
    if is_platform_admin():
        return None
    org_id = token_org_id()
    if org_id is None:
        raise NoOrganisationError
    return org_id


def load_keyed_layers(
    database: DB, org_id: int, team_id: int | None
) -> list[tuple[str, SandboxPolicy]]:
    """Parse the stored policies that apply to a scope, most general first, keyed by scope key.

    Each row is read exactly once. A scope without a row is left out, so its fields stay unset.
    A row that no longer parses raises ``StoredPolicyError``; the layer is never skipped.
    Synchronous: call it through ``asyncio.to_thread``.
    """
    keys = [GLOBAL_SCOPE_KEY, org_scope_key(org_id)]
    if team_id is not None:
        keys.append(team_scope_key(team_id))
    layers: list[tuple[str, SandboxPolicy]] = []
    for key in keys:
        row = find_policy(database, key)
        if row is None:
            continue
        try:
            layers.append((key, parse_policy(row_document(row))))
        except (PolicyError, ValueError) as exc:
            path = getattr(exc, "path", "") or "document"
            logger.error("stored ai sandbox policy invalid: scope_key=%s field=%s", key, path)
            raise StoredPolicyError(key, path) from None
    return layers


def load_layers(database: DB, org_id: int, team_id: int | None) -> list[SandboxPolicy]:
    """The parsed policies from ``load_keyed_layers``, without their scope keys."""
    return [policy for _, policy in load_keyed_layers(database, org_id, team_id)]


_EXPECTED_CONFLICT_SQLSTATES = frozenset({"23505", "23503"})  # unique_violation, foreign_key
_EXPECTED_MYSQL_ERRNOS = frozenset({1062, 1451, 1452})  # duplicate entry, foreign key parent/child
_SQLITE_CONFLICT_TEXT = ("UNIQUE constraint failed", "FOREIGN KEY constraint failed")


def _is_expected_conflict(exc: IntegrityError) -> bool:
    """True for the unique or foreign-key conflicts a write can legitimately hit.

    The driver's code decides: a PyMySQL errno first, then a PostgreSQL SQLSTATE. Message
    text is read only when there is no code at all (SQLite). PostgreSQL error detail can quote
    row values, so text must never upgrade a coded error to a 409.

    The errno must be checked before the SQLSTATE. PyMySQL gives duplicate entry, foreign key
    and NOT NULL failures the same SQLSTATE, "23000", so only the errno tells them apart. The
    driver's text is never logged or returned.
    """
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", ())
    if args and type(args[0]) is int:  # PyMySQL: errno is the first argument
        return args[0] in _EXPECTED_MYSQL_ERRNOS
    sqlstate = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    if isinstance(sqlstate, str):
        return sqlstate in _EXPECTED_CONFLICT_SQLSTATES
    text = str(orig) if orig is not None else ""
    return any(marker in text for marker in _SQLITE_CONFLICT_TEXT)


def classify_db_error(exc: SQLAlchemyError, action: str) -> tuple[int, str]:
    """Map a database failure to ``(status, fixed message)`` for a policy write or delete.

    409 only for an expected unique or foreign-key conflict. 503 for an operational outage.
    Anything else, including an unexpected integrity failure, is 500. The message is fixed.

    The log line carries the action, the status, the exception class and the last three stack
    frames as file:line:function. It never carries the exception text: SQLAlchemy embeds the
    bound parameters, which include the submitted document.
    """
    if isinstance(exc, IntegrityError) and _is_expected_conflict(exc):
        status, message = 409, "Revision conflict; reload the policy and retry"
    elif isinstance(exc, OperationalError):
        status, message = 503, "Policy store unavailable"
    else:
        status, message = 500, "Policy store error"
    frames = [
        f"{fs.filename}:{fs.lineno}:{fs.name}"
        for fs in traceback.extract_tb(exc.__traceback__)[-3:]
    ]
    logger.error(
        "ai_sandbox %s failed: status=%d class=%s frames=%s",
        action,
        status,
        type(exc).__name__,
        " <- ".join(frames),
    )
    return status, message


def _is_unset(value: object, attr: str) -> bool:
    """True when a layer does not set a field. An empty ``deny`` tuple is the unset default."""
    if attr == "deny":
        return not value
    return value is None


def unset_fields(layers: list[SandboxPolicy]) -> list[str]:
    """Sorted dotted names of the fields that none of ``layers`` sets.

    Callers pass the global and org layers only, so a field that only a team layer sets is
    still reported as unset at the org level.
    """
    names = [
        dotted
        for dotted, attr in _FIELD_PATHS
        if all(_is_unset(getattr(layer, attr), attr) for layer in layers)
    ]
    return sorted(names)


#: Characters a stored text value may not carry: C0 and DEL controls, and lone surrogates. A JSON
#: ``\\ud800`` escape decodes to a surrogate that no database driver can store.
UNSAFE_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")


def scrub_unsafe(value: str) -> str:
    """``value`` with each unsafe character replaced by '?'. Length is preserved."""
    return UNSAFE_CHARS_RE.sub("?", value)


def strict_text(name: str, value: object, max_len: int) -> str:
    """A required body string, trimmed, non-empty, at most ``max_len`` long, with no control chars.

    Anything else, including a non-string such as a boolean, raises ``BadFieldError``.
    """
    if type(value) is not str:
        raise BadFieldError(name)
    trimmed = value.strip()
    if not trimmed or len(trimmed) > max_len or UNSAFE_CHARS_RE.search(trimmed):
        raise BadFieldError(name)
    try:
        trimmed.encode("utf-8")
    except UnicodeEncodeError as exc:  # a lone surrogate from a JSON \ud800 escape
        raise BadFieldError(name) from exc
    return trimmed


def strict_int_range(name: str, value: object, low: int, high: int) -> int | None:
    """A body integer in ``low..high``, or None when absent. Booleans and strings are refused."""
    result = strict_int(name, value, low)
    if result is not None and result > high:
        raise BadFieldError(name)
    return result


def bad_field(name: str) -> tuple:
    """A fixed 400 naming one refused field. The submitted value is never echoed."""
    return jsonify({"error": _INVALID_FIELD, "field": name[:MAX_ERROR_FIELD_CHARS]}), 400


def org_exists(database: DB, org_id: int) -> bool:
    """True when the organisation row exists."""
    return database(database.organizations.id == org_id).select().first() is not None


def team_in_org(database: DB, team_id: int, org_id: int) -> bool:
    """True when ``team_id`` exists and belongs to ``org_id``."""
    team = database(database.teams.id == team_id).select().first()
    return team is not None and team.organization_id == org_id


def team_visible(database: DB, team_id: int, org_id: int | None) -> bool:
    """True when the team exists and is in ``org_id``. A platform admin (``None``) sees any team."""
    if org_id is None:
        return database(database.teams.id == team_id).select().first() is not None
    return team_in_org(database, team_id, org_id)


def require_db(handle: DB | None) -> DB:
    """Narrow the process-wide penguin-dal handle away from ``None``.

    ``extensions.db`` starts unset before ``init_db()`` runs at startup. Every route runs after
    that point. Callers pass their module's ``db`` at call time so that tests can repoint it.
    """
    if handle is None:
        raise RuntimeError("database not initialized")
    return handle


def model_table(model: type) -> Table:
    """The SQLAlchemy ``Table`` behind a model, typed for Core ``insert``/``update``/``select``."""
    return cast(Table, model.__table__)  # type: ignore[attr-defined]


_MACHINE_DB_MESSAGES = {
    409: "Request conflicts with stored state; retry",
    503: "Machine store unavailable",
    500: "Machine store error",
}


def machine_db_errors(f: Callable[..., Any]) -> Callable[..., Any]:
    """Answer a database failure on a machine route with the fixed ``machine_db_error`` body."""

    @wraps(f)
    async def decorated_function(*args: Any, **kwargs: Any) -> Any:
        try:
            return await f(*args, **kwargs)
        except SQLAlchemyError as exc:
            return machine_db_error(exc, f.__name__)

    return decorated_function


def machine_db_error(exc: SQLAlchemyError, action: str) -> tuple[Any, int]:
    """Map a database failure on a machine route to a fixed ``(body, status)``.

    ``classify_db_error`` decides the status and logs without the driver text. This keeps the
    policy-specific message out of machine responses.
    """
    status, _ = classify_db_error(exc, action)
    return jsonify({"error": _MACHINE_DB_MESSAGES[status]}), status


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
