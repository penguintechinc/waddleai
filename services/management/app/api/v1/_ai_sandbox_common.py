"""Shared helpers for the AI sandbox policy API: flag gate, body limit, tenancy and layer loading.

The policy routes in ``ai_sandbox_policies`` import from here. Nothing in this module writes to
the database; the write path lives beside the routes so that each transaction is visible in one
place.
"""

import asyncio
import json
from collections.abc import Callable
from functools import wraps
from typing import Any

from penguin_dal.db import DB
from quart import g, jsonify, request

from shared.ai_sandbox import SandboxPolicy, parse_policy
from shared.auth.permissions import Permission
from shared.utils.feature_flags import is_feature_enabled

#: Feature flag gating the whole AI sandbox API. Default OFF: every route answers 404 while off.
AI_SANDBOX_FLAG = "waddleai.ai_sandbox"

#: Largest accepted policy request body. Checked before validation, so an oversized body is 413.
MAX_POLICY_BODY_BYTES = 300 * 1024

#: The longest ``field`` a validation error may return, so no path can be echoed unbounded.
MAX_ERROR_FIELD_CHARS = 200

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


def load_layers(
    database: DB, org_id: int | None, team_id: int | None
) -> list[tuple[str, SandboxPolicy]]:
    """Parse the stored policies that apply to a caller, most general first.

    Returns ``(scope_key, policy)`` pairs for the global, org and team scopes that have a
    policy. Scopes without a row are left out, so their fields stay unset. Synchronous: call it
    through ``asyncio.to_thread``.
    """
    keys = [GLOBAL_SCOPE_KEY]
    if org_id is not None:
        keys.append(org_scope_key(org_id))
    if team_id is not None:
        keys.append(team_scope_key(team_id))
    layers: list[tuple[str, SandboxPolicy]] = []
    for key in keys:
        row = find_policy(database, key)
        if row is not None:
            layers.append((key, parse_policy(row_document(row))))
    return layers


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
