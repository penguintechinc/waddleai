"""Create tables for ephemeral AI sessions and lightweight AgentWorkflows.

Revision ID: 035_ephemeral_sessions_workflows
Revises: 034_llamacpp_rotation_lease
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "035_ephemeral_sessions_workflows"
down_revision: str | None = "034_llamacpp_rotation_lease"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BIGINT_PK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

_TABLES: tuple[str, ...] = (
    "workflow_runs",
    "workflow_revisions",
    "workflow_definitions",
    "workflow_git_repos",
    "ephemeral_sessions",
)


def _existing_tables() -> set[str]:
    """Return existing table names in the target database."""
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    """Create ephemeral_sessions and workflow_* tables idempotently."""
    existing = _existing_tables()

    if "ephemeral_sessions" not in existing:
        op.create_table(
            "ephemeral_sessions",
            sa.Column("id", _BIGINT_PK, primary_key=True, autoincrement=True),
            sa.Column("public_id", sa.String(36), nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("team_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("model", sa.String(255), nullable=False),
            sa.Column("mcp_endpoint_ids", sa.JSON(), nullable=True),
            sa.Column("ttl_seconds", sa.Integer(), nullable=False, server_default="3600"),
            sa.Column("status", sa.SmallInteger(), nullable=False, server_default="1"),
            sa.Column("turn_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("token_count", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("purged_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.UniqueConstraint("public_id", name="uq_ephemeral_sessions_public_id"),
        )
        op.create_index(
            "idx_ephemeral_sessions_org_user",
            "ephemeral_sessions",
            ["organization_id", "user_id"],
        )
        op.create_index(
            "idx_ephemeral_sessions_expires_status",
            "ephemeral_sessions",
            ["expires_at", "status"],
        )

    if "workflow_git_repos" not in existing:
        op.create_table(
            "workflow_git_repos",
            sa.Column("id", _BIGINT_PK, primary_key=True, autoincrement=True),
            sa.Column("public_id", sa.String(36), nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("team_id", sa.Integer(), nullable=True),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("repo_url", sa.String(1024), nullable=False),
            sa.Column("default_branch", sa.String(128), nullable=False, server_default="main"),
            sa.Column("auth_type", sa.SmallInteger(), nullable=False, server_default="1"),
            sa.Column("encrypted_credential", sa.String(2048), nullable=True),
            sa.Column("last_sync_status", sa.SmallInteger(), nullable=False, server_default="1"),
            sa.Column("last_commit_sha", sa.String(64), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.String(512), nullable=True),
            sa.Column("created_by", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
            sa.UniqueConstraint("public_id", name="uq_workflow_git_repos_public_id"),
            sa.UniqueConstraint("organization_id", "name", name="uq_workflow_git_repos_org_name"),
        )

    if "workflow_definitions" not in existing:
        op.create_table(
            "workflow_definitions",
            sa.Column("id", _BIGINT_PK, primary_key=True, autoincrement=True),
            sa.Column("public_id", sa.String(36), nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("team_id", sa.Integer(), nullable=True),
            sa.Column("git_repo_id", _BIGINT_PK, nullable=True),
            sa.Column("slug", sa.String(63), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("mode", sa.SmallInteger(), nullable=False, server_default="2"),
            sa.Column("current_revision_id", _BIGINT_PK, nullable=True),
            sa.Column("git_commit_sha", sa.String(64), nullable=True),
            sa.Column("created_by", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(
                ["git_repo_id"], ["workflow_git_repos.id"], ondelete="SET NULL"
            ),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
            sa.UniqueConstraint("public_id", name="uq_workflow_definitions_public_id"),
            sa.UniqueConstraint("organization_id", "slug", name="uq_workflow_definitions_org_slug"),
        )

    if "workflow_revisions" not in existing:
        op.create_table(
            "workflow_revisions",
            sa.Column("id", _BIGINT_PK, primary_key=True, autoincrement=True),
            sa.Column("public_id", sa.String(36), nullable=False),
            sa.Column("workflow_id", _BIGINT_PK, nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("manifest_digest", sa.String(64), nullable=False),
            sa.Column("manifest_yaml", sa.Text(), nullable=False),
            sa.Column("scripts_bundle", sa.JSON(), nullable=True),
            sa.Column("source_prompt", sa.Text(), nullable=True),
            sa.Column("created_by", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(
                ["workflow_id"], ["workflow_definitions.id"], ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
            sa.UniqueConstraint("public_id", name="uq_workflow_revisions_public_id"),
            sa.UniqueConstraint("workflow_id", "version", name="uq_workflow_revisions_wf_version"),
        )

    if "workflow_runs" not in existing:
        op.create_table(
            "workflow_runs",
            sa.Column("id", _BIGINT_PK, primary_key=True, autoincrement=True),
            sa.Column("public_id", sa.String(36), nullable=False),
            sa.Column("workflow_id", _BIGINT_PK, nullable=False),
            sa.Column("revision_id", _BIGINT_PK, nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("team_id", sa.Integer(), nullable=True),
            sa.Column("triggered_by", sa.Integer(), nullable=True),
            sa.Column("status", sa.SmallInteger(), nullable=False, server_default="1"),
            sa.Column("k8s_namespace", sa.String(255), nullable=True),
            sa.Column("k8s_job_name", sa.String(63), nullable=True),
            sa.Column("input_payload", sa.JSON(), nullable=True),
            sa.Column("output_payload", sa.JSON(), nullable=True),
            sa.Column("step_trace", sa.JSON(), nullable=True),
            sa.Column("error_message", sa.String(1024), nullable=True),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(
                ["workflow_id"], ["workflow_definitions.id"], ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(
                ["revision_id"], ["workflow_revisions.id"], ondelete="RESTRICT"
            ),
            sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["triggered_by"], ["users.id"], ondelete="SET NULL"),
            sa.UniqueConstraint("public_id", name="uq_workflow_runs_public_id"),
        )
        op.create_index(
            "idx_workflow_runs_org_wf_created",
            "workflow_runs",
            ["organization_id", "workflow_id", "created_at"],
        )
        op.create_index("idx_workflow_runs_status", "workflow_runs", ["status"])


def downgrade() -> None:
    """Drop ephemeral_sessions and workflow_* tables in reverse dependency order."""
    existing = _existing_tables()
    for table in _TABLES:
        if table in existing:
            op.drop_table(table)
