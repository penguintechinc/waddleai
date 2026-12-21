"""Migration 035: create openshell_configs table for per-org OpenShell settings."""

import os

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

ALEMBIC_DIR = os.path.abspath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "..",
        "..",
        "..",
        "services",
        "management",
        "alembic",
    )
)
REV = "035_openshell_configs"
PREV = "034_llamacpp_rotation_lease"
TABLE = "openshell_configs"
EXPECTED_COLUMNS = {
    "id",
    "public_id",
    "organization_id",
    "enabled",
    "gateway_url",
    "sandbox_driver",
    "default_network_policy",
    "max_sandboxes_per_tenant",
    "sandbox_idle_timeout_seconds",
    "policy_prover_enabled",
    "enforce_waddleai_proxy",
    "client_bootstrap_enabled",
    "allowed_egress_domains",
    "allowed_binaries",
    "policy_yaml",
    "config_json",
    "updated_at",
}


def _cfg(url: str) -> Config:
    """Build an Alembic config pointed at the management migrations."""
    cfg = Config()
    cfg.set_main_option("script_location", ALEMBIC_DIR)
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def test_chain_035_follows_034_and_is_head() -> None:
    """035 revises 034 and is the single Alembic head."""
    script = ScriptDirectory.from_config(_cfg("sqlite://"))
    assert script.get_revision(REV).down_revision == PREV
    assert script.get_heads() == [REV]


def test_upgrade_downgrade_and_idempotency(tmp_path, monkeypatch) -> None:
    """Creates openshell_configs with expected columns; re-runs and downgrades safely."""
    url = f"sqlite:///{tmp_path / 'm035.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE organizations (id INTEGER PRIMARY KEY)"))

    command.stamp(_cfg(url), PREV)
    command.upgrade(_cfg(url), REV)
    inspector = sa.inspect(engine)
    assert TABLE in inspector.get_table_names()
    cols = {c["name"] for c in inspector.get_columns(TABLE)}
    assert EXPECTED_COLUMNS.issubset(cols)

    # Idempotent re-run when table already exists.
    command.stamp(_cfg(url), PREV)
    command.upgrade(_cfg(url), REV)
    assert TABLE in sa.inspect(engine).get_table_names()

    command.downgrade(_cfg(url), PREV)
    assert TABLE not in sa.inspect(engine).get_table_names()

    # Idempotent downgrade when table is already absent.
    command.stamp(_cfg(url), REV)
    command.downgrade(_cfg(url), PREV)
    assert TABLE not in sa.inspect(engine).get_table_names()
