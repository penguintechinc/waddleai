"""AI sandbox schema: policies, policy revisions, enrollment tokens, machines, instances, audit.

WaddleAI centrally manages gVisor sandbox policies and the machines enrolled to run them. Creates
six tables. Policy revisions carry no foreign key to policies, so their history outlives a deleted
policy. Team foreign keys use ON DELETE RESTRICT so deleting a team can never silently widen or
orphan access; machine child rows (instances, audit events) cascade with their machine.

Safe on a populated database: every table is created only when absent, so a database that
``init_schema()``/``create_all`` already built is a no-op. Downgrade drops only tables present.

Revision ID: 035_ai_sandbox
Revises: 034_llamacpp_rotation_lease
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "035_ai_sandbox"
down_revision: str | None = "034_llamacpp_rotation_lease"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_POLICIES = "ai_sandbox_policies"
_REVISIONS = "ai_sandbox_policy_revisions"
_TOKENS = "ai_sandbox_enrollment_tokens"
_MACHINES = "ai_sandbox_machines"
_INSTANCES = "ai_sandbox_instances"
_AUDIT = "ai_sandbox_audit_events"

# Drop order: children before parents (SQLite does not enforce FKs by default, but Postgres does).
_DROP_ORDER = (_AUDIT, _INSTANCES, _MACHINES, _TOKENS, _REVISIONS, _POLICIES)


def _has_table(name: str) -> bool:
    """True when ``name`` already exists (re-run safe, and init_schema()-built databases)."""
    return name in set(sa.inspect(op.get_bind()).get_table_names())


def _index(table: str, column: str) -> None:
    """Index one FK column; named ``ix_<table>_<column>`` to match the model."""
    op.create_index(f"ix_{table}_{column}", table, [column])


def _create_policies() -> None:
    """Create ``ai_sandbox_policies`` (one row per scope)."""
    op.create_table(
        _POLICIES,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("scope_type", sa.String(255), nullable=False),
        sa.Column("scope_key", sa.String(255), nullable=False),
        sa.Column(
            "organization_id", sa.Integer(), sa.ForeignKey("organizations.id"), nullable=True
        ),
        sa.Column(
            "team_id",
            sa.Integer(),
            sa.ForeignKey("teams.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("document", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("scope_key", name="uq_ai_sandbox_policies_scope_key"),
        sqlite_autoincrement=True,
    )
    _index(_POLICIES, "organization_id")
    _index(_POLICIES, "team_id")


def _create_revisions() -> None:
    """Create ``ai_sandbox_policy_revisions``; no FKs, so history outlives its policy and org."""
    op.create_table(
        _REVISIONS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("policy_id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=True),
        sa.Column("scope_key", sa.String(255), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("document", sa.JSON(), nullable=True),
        sa.Column("deleted", sa.Boolean(), nullable=False),
        sa.Column("changed_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "policy_id", "revision", name="uq_ai_sandbox_policy_revisions_policy_revision"
        ),
    )
    _index(_REVISIONS, "organization_id")
    _index(_REVISIONS, "scope_key")


def _create_tokens() -> None:
    """Create ``ai_sandbox_enrollment_tokens`` (only the token hash is stored)."""
    op.create_table(
        _TOKENS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "organization_id", sa.Integer(), sa.ForeignKey("organizations.id"), nullable=False
        ),
        sa.Column(
            "team_id",
            sa.Integer(),
            sa.ForeignKey("teams.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("label", sa.String(255), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("token_hash", name="uq_ai_sandbox_enrollment_tokens_hash"),
    )
    _index(_TOKENS, "organization_id")
    _index(_TOKENS, "team_id")


def _create_machines() -> None:
    """Create ``ai_sandbox_machines``."""
    op.create_table(
        _MACHINES,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("public_id", sa.String(36), nullable=False),
        sa.Column(
            "organization_id", sa.Integer(), sa.ForeignKey("organizations.id"), nullable=False
        ),
        sa.Column(
            "team_id",
            sa.Integer(),
            sa.ForeignKey("teams.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("platform", sa.String(255), nullable=False),
        sa.Column("module_version", sa.String(255), nullable=False),
        sa.Column("credential_hash", sa.String(64), nullable=False),
        sa.Column("pending_credential_hash", sa.String(64), nullable=True),
        sa.Column("credential_expires_at", sa.DateTime(), nullable=False),
        sa.Column("applied_etag", sa.String(255), nullable=True),
        sa.Column("last_error", sa.String(500), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("public_id", name="uq_ai_sandbox_machines_public_id"),
    )
    _index(_MACHINES, "organization_id")
    _index(_MACHINES, "team_id")


def _create_instances() -> None:
    """Create ``ai_sandbox_instances``; rows cascade with their machine."""
    op.create_table(
        _INSTANCES,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "machine_id",
            sa.Integer(),
            sa.ForeignKey("ai_sandbox_machines.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sandbox_id", sa.String(255), nullable=False),
        sa.Column("agent", sa.String(255), nullable=False),
        sa.Column("state", sa.String(255), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("stop_requested_at", sa.DateTime(), nullable=True),
        sa.Column("stop_requested_by", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "machine_id", "sandbox_id", name="uq_ai_sandbox_instances_machine_sandbox"
        ),
    )


def _create_audit() -> None:
    """Create ``ai_sandbox_audit_events``; no workspace paths or user names are stored."""
    op.create_table(
        _AUDIT,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "machine_id",
            sa.Integer(),
            sa.ForeignKey("ai_sandbox_machines.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "organization_id", sa.Integer(), sa.ForeignKey("organizations.id"), nullable=False
        ),
        sa.Column("event_id", sa.String(255), nullable=False),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.Column("sandbox_id", sa.String(255), nullable=False),
        sa.Column("host", sa.String(253), nullable=True),
        sa.Column("port", sa.Integer(), nullable=True),
        sa.Column("binary_path", sa.String(1024), nullable=True),
        sa.Column("allowed", sa.Boolean(), nullable=False),
        sa.Column("matched_rule", sa.String(255), nullable=True),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "machine_id", "event_id", name="uq_ai_sandbox_audit_events_machine_event"
        ),
    )
    op.create_index(
        "ix_ai_sandbox_audit_events_org_occurred", _AUDIT, ["organization_id", "occurred_at"]
    )
    op.create_index(
        "ix_ai_sandbox_audit_events_machine_received", _AUDIT, ["machine_id", "received_at"]
    )


_CREATORS = (
    (_POLICIES, _create_policies),
    (_REVISIONS, _create_revisions),
    (_TOKENS, _create_tokens),
    (_MACHINES, _create_machines),
    (_INSTANCES, _create_instances),
    (_AUDIT, _create_audit),
)


def upgrade() -> None:
    """Create each AI sandbox table that does not already exist."""
    for name, create in _CREATORS:
        if not _has_table(name):
            create()


def downgrade() -> None:
    """Drop each AI sandbox table that exists."""
    for name in _DROP_ORDER:
        if _has_table(name):
            op.drop_table(name)
