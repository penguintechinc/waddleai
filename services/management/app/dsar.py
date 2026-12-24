"""Data-subject-rights (DSAR) support for the management service.

Implements the storage-agnostic logic behind the two statutory rights the
management API must offer at every licence tier (GDPR Art. 15 right of access /
export and Art. 17 right to erasure) over the ``users`` identity table and the
per-user content stores that reference it.

The identity row is anonymized in place rather than hard-deleted: foreign keys
from ``api_keys``, ``token_usage``, ``usage_logs`` and friends must keep
resolving. Per-user *content* (memory, scratchpad, content-filter excerpts,
security-log prompt samples, IP addresses) is different: it is personal data
in its own right, so erasure scrubs or deletes it, scoped strictly to the
subject's ``user_id`` (plus rows attributed only via the subject's ``api_keys``
when ``user_id`` is NULL). Event rows are kept with their action/decision
columns so the audit trail stays intact.

Erasure runs as ONE database transaction (``erase_user_records``): either every
step lands or none does.

Helpers that do not touch the database are pure and unit-testable. Everything
that does takes a penguin-dal ``DB`` handle.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, or_, select, update

# The complete set of columns in the ``users`` identity table that hold direct
# personal data. Single source of truth for both the export view and the
# erasure anonymizer.
PII_FIELDS: tuple[str, ...] = (
    "username",
    "email",
    "password_hash",
    "last_login_ip",
    "current_login_ip",
)

# Tombstone sentinels used when anonymizing. The username/email variants embed
# the row id so the ``unique`` constraints on both columns still hold after
# erasure, and use RFC 2606's reserved ``.invalid`` TLD so the address can
# never be routable. The password sentinel is not a valid bcrypt digest, so
# ``bcrypt.verify`` can never succeed against it (the account is also disabled).
ERASED_USERNAME_PREFIX = "erased-user-"
ERASED_EMAIL_DOMAIN = "deleted.invalid"
# Not a valid bcrypt digest -> bcrypt.verify can never succeed; account is also
# disabled. A sentinel, never a real credential.
ERASED_PASSWORD_SENTINEL = "!erased"  # noqa: S105 # nosec B105


def anonymized_values(user_id: int) -> dict[str, Any]:
    """Return the ``users`` column updates that erase a subject's PII in place."""
    return {
        "username": f"{ERASED_USERNAME_PREFIX}{user_id}",
        "email": f"erased-{user_id}@{ERASED_EMAIL_DOMAIN}",
        "password_hash": ERASED_PASSWORD_SENTINEL,
        "last_login_ip": None,
        "current_login_ip": None,
        "enabled": False,
    }


def content_filter_scrub_values() -> dict[str, Any]:
    """Personal columns of ``content_filter_audit_log`` nulled on erasure.

    Keeps ``id``, ``timestamp``, ``phase``, ``action_taken``, ``auditor_decision``,
    ``degraded``, linkage ids and the per-category ``redaction_counts`` so the
    audit event survives. ``ip_address`` and the sampled/matched text columns
    are personal and are removed.
    """
    return {
        "ip_address": None,
        "text_sample": None,
        "violations_json": None,
        "intent_categories": None,
    }


def security_log_scrub_values() -> dict[str, Any]:
    """Personal columns of ``security_logs`` nulled on erasure.

    The event row (timestamp, threat_type, severity, blocked) is kept.
    """
    return {
        "ip_address": None,
        "prompt_sample": None,
        "request_hash": None,
        "detection_rules": None,
    }


def is_erased(row: Any) -> bool:
    """True when a ``users`` row already carries the erasure tombstone."""
    username = getattr(row, "username", None) or ""
    return username.startswith(ERASED_USERNAME_PREFIX)


def _iso(value: Any) -> str | None:
    """ISO-8601 for a datetime column, ``None`` for an empty one."""
    return value.isoformat() if isinstance(value, datetime) else None


def _jsonable(row: Any) -> dict[str, Any]:
    """Dict copy of a row with datetimes rendered as ISO-8601 strings."""
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in dict(row).items()}


def export_identity(row: Any) -> dict[str, Any]:
    """Serialize a ``users`` row into the DSAR access payload.

    Discloses every identity field except the password hash: the manifest states
    that a credential digest is stored, but returning the digest itself is a
    security risk and adds no access-right value.
    """
    return {
        "id": row.id,
        "username": row.username,
        "email": row.email,
        "role": row.role,
        "organization_id": row.organization_id,
        "enabled": row.enabled,
        "default_model": row.default_model,
        "token_quota_daily": row.token_quota_daily,
        "token_quota_monthly": row.token_quota_monthly,
        "created_at": _iso(row.created_at),
        "last_login_at": _iso(row.last_login_at),
        "current_login_at": _iso(getattr(row, "current_login_at", None)),
        "last_login_ip": getattr(row, "last_login_ip", None),
        "current_login_ip": getattr(row, "current_login_ip", None),
        "login_count": row.login_count,
    }


def data_holding_manifest() -> list[dict[str, Any]]:
    """Describe every place personal data about a user is held (GDPR Art. 15).

    Each entry states whether the subject's data is held there (``contains_pii``),
    what erasure does to it (``erasure``) and whether the export includes it
    (``export``). Entries whose ``erasure`` starts with ``NOT HANDLED`` are known
    gaps: they are listed here and in the erasure report rather than silently
    omitted.
    """
    return [
        {
            "table": "users",
            "description": (
                "Identity record: username, email, password hash, role, "
                "organization, token quotas and login-tracking metadata "
                "(timestamps and IP addresses)."
            ),
            "contains_pii": True,
            "reference": "primary identity row (subject of this export/erasure)",
            "erasure": (
                "anonymized in place (tombstone username/email, password sentinel, "
                "IPs cleared, account disabled)"
            ),
            "export": "identity fields except password hash",
        },
        {
            "table": "team_members",
            "description": "The user's team membership and team role (ids only, no personal data).",
            "contains_pii": False,
            "reference": "team_members.user_id -> users.id",
            "erasure": "retained (id reference only; subject row is tombstoned)",
            "export": "no",
        },
        {
            "table": "api_keys",
            "description": "API credentials issued to the user; keys are stored hashed.",
            "contains_pii": False,
            "reference": "api_keys.user_id -> users.id",
            "erasure": "retained (hashed credential, id reference; subject disabled)",
            "export": "no",
        },
        {
            "table": "virtual_keys",
            "description": "Virtual/proxy keys issued to the user; stored hashed.",
            "contains_pii": False,
            "reference": "virtual_keys.user_id -> users.id",
            "erasure": "retained (hashed credential, id reference; subject disabled)",
            "export": "no",
        },
        {
            "table": "token_usage",
            "description": "Per-request token and cost accounting (no IP, no content).",
            "contains_pii": False,
            "reference": "token_usage.user_id -> users.id",
            "erasure": "retained (accounting; id reference only)",
            "export": "no",
        },
        {
            "table": "usage_logs",
            "description": (
                "Request/usage log entries: endpoint, model, token counts (no IP, no content)."
            ),
            "contains_pii": False,
            "reference": "usage_logs.user_id -> users.id",
            "erasure": "retained (accounting; id reference only)",
            "export": "no",
        },
        {
            "table": "security_logs",
            "description": (
                "Security events attributed to the user, including client IP address, "
                "a sampled prompt excerpt, and a request hash."
            ),
            "contains_pii": True,
            "reference": "security_logs.user_id -> users.id (or api_key_id when user_id NULL)",
            "erasure": (
                "ip_address, prompt_sample, request_hash, detection_rules nulled; event row kept"
            ),
            "export": "yes",
        },
        {
            "table": "content_filter_audit_log",
            "description": (
                "Content-filter decisions attributed to the user: client IP address and "
                "a sampled excerpt of request content with matched violations."
            ),
            "contains_pii": True,
            "reference": (
                "content_filter_audit_log.user_id -> users.id (or api_key_id when user_id NULL)"
            ),
            "erasure": (
                "ip_address, text_sample, violations_json, intent_categories nulled; "
                "event row and action kept"
            ),
            "export": "yes",
        },
        {
            "table": "memory_embeddings",
            "description": (
                "Conversational memory content and vectors for the user (personal scope)."
            ),
            "contains_pii": True,
            "reference": "memory_embeddings.user_id -> users.id",
            "erasure": (
                "personal-scope rows deleted; NOT HANDLED: org-scope rows the user authored "
                "(shared content, author_user_id NOT NULL) are retained pending DPO decision"
            ),
            "export": "yes (owned rows and rows authored by the subject)",
        },
        {
            "table": "session_scratchpad",
            "description": "Per-session key/value working memory written for the user.",
            "contains_pii": True,
            "reference": "session_scratchpad.user_id -> users.id",
            "erasure": "rows deleted",
            "export": "yes",
        },
        {
            "table": "conversation_summaries",
            "description": "Summaries of the user's conversations (content).",
            "contains_pii": True,
            "reference": "conversation_summaries.author_user_id -> users.id",
            "erasure": (
                "rows authored by the subject and not org-scope deleted; NOT HANDLED: "
                "org-scope summaries the user authored are retained pending DPO decision"
            ),
            "export": "yes (authored rows)",
        },
        {
            "table": "rag_documents",
            "description": (
                "Organization knowledge-base documents; the uploader is recorded in "
                "author_user_id. Document content is organizational, not the user's."
            ),
            "contains_pii": True,
            "reference": "rag_documents.author_user_id -> users.id",
            "erasure": (
                "author_user_id unlinked (NULL); document content retained as "
                "organizational knowledge"
            ),
            "export": "yes (document ids, collection, source, created_at only)",
        },
        {
            "table": "local_generation_samples",
            "description": "Local-model timing samples attributed to the user (no content).",
            "contains_pii": False,
            "reference": "local_generation_samples.user_id -> users.id",
            "erasure": "user_id unlinked (NULL); timing data retained",
            "export": "no",
        },
        {
            "table": "ailb_usage_records",
            "description": (
                "Usage records imported from the legacy AILB system, keyed by a string user id."
            ),
            "contains_pii": True,
            "reference": "ailb_usage_records.user_id (string, no foreign key)",
            "erasure": "NOT HANDLED: the string id has no established mapping to users.id",
            "export": "NOT HANDLED",
        },
        {
            "table": "mcp_user_links",
            "description": (
                "Per-user linkage to MCP endpoints, holding encrypted OAuth access "
                "and refresh tokens."
            ),
            "contains_pii": True,
            "reference": "mcp_user_links.user_uuid (string, no foreign key to users)",
            "erasure": (
                "NOT HANDLED: keyed by user_uuid with no column that maps it to "
                "users.id; encrypted OAuth tokens remain"
            ),
            "export": "NOT HANDLED",
        },
        {
            "table": "audit_log",
            "description": "Administrative audit trail of actions taken by and on the subject.",
            "contains_pii": False,
            "reference": "audit_log.user_id -> users.id",
            "erasure": "retained (accountability record; id reference only)",
            "export": "no",
        },
    ]


def _owned_clause(table: Any, user_id: int, api_key_ids: list[int]) -> Any:
    """Rows attributed to the subject.

    Matches ``user_id`` equal to the subject, or ``user_id`` NULL with
    ``api_key_id`` among the subject's own keys.
    """
    clause = table.c.user_id == user_id
    if api_key_ids:
        clause = or_(clause, and_(table.c.user_id.is_(None), table.c.api_key_id.in_(api_key_ids)))
    return clause


def _subject_api_key_ids(conn: Any, tables: Any, user_id: int) -> list[int]:
    api_keys = tables["api_keys"]
    rows = conn.execute(select(api_keys.c.id).where(api_keys.c.user_id == user_id))
    return [int(r[0]) for r in rows]


def export_content(db: Any, user_id: int) -> dict[str, list[dict[str, Any]]]:
    """Per-user content from the content stores, for the access payload (GDPR Art. 15).

    Read-only. Returns one list per store with the personal columns the erasure
    touches, so the subject sees exactly what would be scrubbed.
    """
    tables = db.tables
    with db.engine.connect() as conn:
        key_ids = _subject_api_key_ids(conn, tables, user_id)

        def _rows(name: str, clause: Any, columns: list[str]) -> list[dict[str, Any]]:
            table = tables[name]
            stmt = select(*[table.c[c] for c in columns]).where(clause)
            return [_jsonable(r._mapping) for r in conn.execute(stmt)]

        mem = tables["memory_embeddings"]
        summ = tables["conversation_summaries"]
        rag = tables["rag_documents"]
        return {
            "memory_embeddings": _rows(
                "memory_embeddings",
                or_(mem.c.user_id == user_id, mem.c.author_user_id == user_id),
                ["id", "session_id", "role", "content", "scope_type", "created_at"],
            ),
            "session_scratchpad": _rows(
                "session_scratchpad",
                tables["session_scratchpad"].c.user_id == user_id,
                ["id", "session_id", "key", "value", "created_at"],
            ),
            "content_filter_audit_log": _rows(
                "content_filter_audit_log",
                _owned_clause(tables["content_filter_audit_log"], user_id, key_ids),
                [
                    "id",
                    "timestamp",
                    "phase",
                    "action_taken",
                    "ip_address",
                    "text_sample",
                    "violations_json",
                ],
            ),
            "security_logs": _rows(
                "security_logs",
                _owned_clause(tables["security_logs"], user_id, key_ids),
                [
                    "id",
                    "timestamp",
                    "threat_type",
                    "severity",
                    "blocked",
                    "ip_address",
                    "prompt_sample",
                ],
            ),
            "conversation_summaries": _rows(
                "conversation_summaries",
                summ.c.author_user_id == user_id,
                ["id", "conversation_id", "summary", "scope_type", "updated_at"],
            ),
            "rag_documents": _rows(
                "rag_documents",
                rag.c.author_user_id == user_id,
                ["id", "collection", "source", "created_at"],
            ),
        }


def erase_user_records(db: Any, user_id: int) -> dict[str, int]:
    """Erase the subject's identity PII and per-user content in ONE transaction.

    Every statement is scoped to ``user_id`` (or to the subject's own api_key
    ids). If any step raises, the whole transaction rolls back and no row
    changes. Returns the rowcount per step for the caller's records.
    """
    tables = db.tables
    counts: dict[str, int] = {}
    with db.engine.begin() as conn:
        users = tables["users"]
        res = conn.execute(
            update(users).where(users.c.id == user_id).values(**anonymized_values(user_id))
        )
        counts["users"] = int(res.rowcount)

        key_ids = _subject_api_key_ids(conn, tables, user_id)

        cfal = tables["content_filter_audit_log"]
        res = conn.execute(
            update(cfal)
            .where(_owned_clause(cfal, user_id, key_ids))
            .values(**content_filter_scrub_values())
        )
        counts["content_filter_audit_log"] = int(res.rowcount)

        sec = tables["security_logs"]
        res = conn.execute(
            update(sec)
            .where(_owned_clause(sec, user_id, key_ids))
            .values(**security_log_scrub_values())
        )
        counts["security_logs"] = int(res.rowcount)

        mem = tables["memory_embeddings"]
        res = conn.execute(
            delete(mem).where(and_(mem.c.user_id == user_id, mem.c.scope_type == "user"))
        )
        counts["memory_embeddings"] = int(res.rowcount)

        scratch = tables["session_scratchpad"]
        res = conn.execute(delete(scratch).where(scratch.c.user_id == user_id))
        counts["session_scratchpad"] = int(res.rowcount)

        summ = tables["conversation_summaries"]
        res = conn.execute(
            delete(summ).where(and_(summ.c.author_user_id == user_id, summ.c.scope_type != "org"))
        )
        counts["conversation_summaries"] = int(res.rowcount)

        rag = tables["rag_documents"]
        res = conn.execute(
            update(rag).where(rag.c.author_user_id == user_id).values(author_user_id=None)
        )
        counts["rag_documents"] = int(res.rowcount)

        local = tables["local_generation_samples"]
        res = conn.execute(update(local).where(local.c.user_id == user_id).values(user_id=None))
        counts["local_generation_samples"] = int(res.rowcount)
    return counts
