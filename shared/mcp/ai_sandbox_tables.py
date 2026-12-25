"""Core table definitions for the AI sandbox MCP tools.

``shared/`` must not import ``services/management``, so these mirror the columns that
``services/management/app/models_ai_sandbox.py`` creates. They are used for queries only and
never create or alter a table. Every column here is either read or written by the adapter.
"""

from __future__ import annotations

import sqlalchemy as sa

metadata = sa.MetaData()

organizations = sa.Table(
    "organizations",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
)

teams = sa.Table(
    "teams",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("organization_id", sa.Integer),
)

ai_sandbox_policies = sa.Table(
    "ai_sandbox_policies",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("scope_type", sa.String(255), nullable=False),
    sa.Column("scope_key", sa.String(255), nullable=False, unique=True),
    sa.Column("organization_id", sa.Integer),
    sa.Column("team_id", sa.Integer),
    sa.Column("document", sa.JSON, nullable=False),
    sa.Column("revision", sa.Integer, nullable=False),
    sa.Column("updated_by", sa.Integer),
    sa.Column("created_at", sa.DateTime, nullable=False),
    sa.Column("updated_at", sa.DateTime, nullable=False),
)

ai_sandbox_policy_revisions = sa.Table(
    "ai_sandbox_policy_revisions",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("policy_id", sa.Integer, nullable=False),
    sa.Column("organization_id", sa.Integer),
    sa.Column("scope_key", sa.String(255), nullable=False),
    sa.Column("revision", sa.Integer, nullable=False),
    sa.Column("document", sa.JSON),
    sa.Column("deleted", sa.Boolean, nullable=False),
    sa.Column("changed_by", sa.Integer),
    sa.Column("created_at", sa.DateTime, nullable=False),
)

ai_sandbox_enrollment_tokens = sa.Table(
    "ai_sandbox_enrollment_tokens",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("organization_id", sa.Integer, nullable=False),
    sa.Column("team_id", sa.Integer),
)

ai_sandbox_machines = sa.Table(
    "ai_sandbox_machines",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("public_id", sa.String(36), nullable=False, unique=True),
    sa.Column("organization_id", sa.Integer, nullable=False),
    sa.Column("team_id", sa.Integer),
    sa.Column("name", sa.String(255), nullable=False),
    sa.Column("platform", sa.String(255), nullable=False),
    sa.Column("module_version", sa.String(255), nullable=False),
    sa.Column("last_seen_at", sa.DateTime),
    sa.Column("revoked_at", sa.DateTime),
    sa.Column("created_at", sa.DateTime, nullable=False),
    sa.Column("applied_etag", sa.String(255)),
    sa.Column("last_error", sa.String(500)),
)

ai_sandbox_instances = sa.Table(
    "ai_sandbox_instances",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("machine_id", sa.Integer, nullable=False),
    sa.Column("sandbox_id", sa.String(255), nullable=False),
    sa.Column("agent", sa.String(255), nullable=False),
    sa.Column("state", sa.String(255), nullable=False),
    sa.Column("started_at", sa.DateTime, nullable=False),
    sa.Column("stop_requested_at", sa.DateTime),
    sa.Column("stop_requested_by", sa.Integer),
    sa.Column("updated_at", sa.DateTime, nullable=False),
)

ai_sandbox_audit_events = sa.Table(
    "ai_sandbox_audit_events",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("machine_id", sa.Integer, nullable=False),
    sa.Column("organization_id", sa.Integer, nullable=False),
    sa.Column("event_id", sa.String(255), nullable=False),
    sa.Column("occurred_at", sa.DateTime, nullable=False),
    sa.Column("sandbox_id", sa.String(255), nullable=False),
    sa.Column("host", sa.String(253)),
    sa.Column("port", sa.Integer),
    sa.Column("binary_path", sa.String(1024)),
    sa.Column("allowed", sa.Boolean, nullable=False),
    sa.Column("matched_rule", sa.String(255)),
    sa.Column("reason", sa.String(500)),
    sa.Column("received_at", sa.DateTime, nullable=False),
)

#: The HTTP audit log, written by the MCP write tools in the same transaction as the change.
#: Mirrors ``services/management/app/models_sqlalchemy.py`` ``AuditLog``; no document content.
audit_log = sa.Table(
    "audit_log",
    metadata,
    sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
    sa.Column("created_at", sa.DateTime, nullable=False),
    sa.Column("user_id", sa.Integer),
    sa.Column("organization_id", sa.Integer),
    sa.Column("method", sa.String(10), nullable=False),
    sa.Column("path", sa.String(512), nullable=False),
    sa.Column("resource_id", sa.String(255)),
    sa.Column("status_code", sa.Integer, nullable=False),
)
