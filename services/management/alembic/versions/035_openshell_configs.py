"""Create ``openshell_configs`` table for per-organization OpenShell settings.

Revision ID: 035_openshell_configs
Revises: 034_llamacpp_rotation_lease
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "035_openshell_configs"
down_revision: str | None = "034_llamacpp_rotation_lease"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "openshell_configs"


def _table_present() -> bool:
    """True when the target table already exists (re-run safe)."""
    return _TABLE in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    """Create the ``openshell_configs`` table with tenant isolation and schema defaults."""
    if _table_present():
        return
    op.create_table(
        _TABLE,
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            primary_key=True,
            autoincrement=True,
        ),
        sa.Column("public_id", sa.String(36), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("gateway_url", sa.String(512), nullable=False, server_default=""),
        sa.Column("sandbox_driver", sa.String(32), nullable=False, server_default="vm"),
        sa.Column("default_network_policy", sa.String(32), nullable=False, server_default="deny"),
        sa.Column("max_sandboxes_per_tenant", sa.Integer(), nullable=False, server_default="16"),
        sa.Column(
            "sandbox_idle_timeout_seconds", sa.Integer(), nullable=False, server_default="1800"
        ),
        sa.Column(
            "policy_prover_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "enforce_waddleai_proxy", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "client_bootstrap_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column("allowed_egress_domains", sa.JSON(), nullable=True),
        sa.Column("allowed_binaries", sa.JSON(), nullable=True),
        sa.Column("policy_yaml", sa.Text(), nullable=False, server_default=""),
        sa.Column("config_json", sa.JSON(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("public_id", name="uq_openshell_configs_public_id"),
        sa.UniqueConstraint("organization_id", name="uq_openshell_configs_org_id"),
    )


def downgrade() -> None:
    """Drop the ``openshell_configs`` table."""
    if not _table_present():
        return
    op.drop_table(_TABLE)
