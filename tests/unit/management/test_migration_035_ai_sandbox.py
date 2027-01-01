"""Migration 035: AI sandbox tables (policies, revisions, tokens, machines, instances, audit).

Covers the chain, the create/drop round trip, re-run and init_schema()-already-built cases, and a
drift guard that compares the migrated schema with the SQLAlchemy models column by column.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from services.management.app.models_sqlalchemy import Base

REPO_ROOT = Path(__file__).resolve().parents[3]
ALEMBIC_DIR = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "..", "..", "..", "services", "management", "alembic")
)  # fmt: skip
REV = "035_ai_sandbox"
PREV = "034_llamacpp_rotation_lease"
_TABLES = (
    "ai_sandbox_policies",
    "ai_sandbox_policy_revisions",
    "ai_sandbox_enrollment_tokens",
    "ai_sandbox_machines",
    "ai_sandbox_instances",
    "ai_sandbox_audit_events",
)


def _cfg(url: str) -> Config:
    """Alembic config pointed at the management migrations."""
    cfg = Config()
    cfg.set_main_option("script_location", ALEMBIC_DIR)
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _fresh(url: str) -> sa.Engine:
    """A new engine for inspection: a pooled engine opened before a migration keeps a stale view."""
    return sa.create_engine(url)


def _present(url: str) -> set[str]:
    """The AI sandbox tables that currently exist."""
    return set(sa.inspect(_fresh(url)).get_table_names()) & set(_TABLES)


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """Empty SQLite DB with the FK targets (organizations, teams), stamped at 034."""
    url = f"sqlite:///{tmp_path / 'm035.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE organizations (id INTEGER PRIMARY KEY)"))
        conn.execute(sa.text("CREATE TABLE teams (id INTEGER PRIMARY KEY)"))
    command.stamp(_cfg(url), PREV)
    yield url, engine
    engine.dispose()


def test_chain_035_follows_034_and_is_head() -> None:
    """035 revises 034 and is the single head."""
    script = ScriptDirectory.from_config(_cfg("sqlite://"))
    assert script.get_revision(REV).down_revision == PREV
    assert script.get_heads() == [REV]


def test_upgrade_creates_six_tables_and_downgrade_drops_them(scratch) -> None:
    """Upgrade creates all six tables; downgrade removes them."""
    url, _engine = scratch
    command.upgrade(_cfg(url), REV)
    assert _present(url) == set(_TABLES)
    command.downgrade(_cfg(url), PREV)
    assert _present(url) == set()


def test_upgrade_twice_is_a_no_op(scratch) -> None:
    """Re-stamping to 034 over an already-migrated DB and upgrading again changes nothing."""
    url, _engine = scratch
    command.upgrade(_cfg(url), REV)
    before = {t: {c["name"] for c in sa.inspect(_fresh(url)).get_columns(t)} for t in _TABLES}
    command.stamp(_cfg(url), PREV)
    command.upgrade(_cfg(url), REV)
    after = {t: {c["name"] for c in sa.inspect(_fresh(url)).get_columns(t)} for t in _TABLES}
    assert before == after


def test_upgrade_is_a_no_op_when_init_schema_already_built_the_tables(scratch) -> None:
    """create_all() built the tables first (init_schema path); the migration only skips them."""
    url, engine = scratch
    Base.metadata.create_all(engine, tables=[Base.metadata.tables[t] for t in _TABLES])
    command.upgrade(_cfg(url), REV)
    assert _present(url) == set(_TABLES)


def _type_key(col_type: sa.types.TypeEngine) -> tuple[str, int | None]:
    """Normalise a model or reflected type to (category, length).

    SQLite reflects ``String(n)`` as ``VARCHAR(n)`` and ``Boolean`` as ``BOOLEAN``, so categories
    are compared rather than class names. Lengths must match exactly.
    """
    if isinstance(col_type, sa.String):
        return ("string", col_type.length)
    for cls, name in (
        (sa.Integer, "int"),
        (sa.Boolean, "bool"),
        (sa.DateTime, "datetime"),
        (sa.JSON, "json"),
    ):
        if isinstance(col_type, cls):
            return (name, None)
    return (type(col_type).__name__, None)


def _model_columns(table: str) -> dict[str, tuple[bool, tuple[str, int | None]]]:
    """Map column name to (expected nullable, normalised type) from the ORM model."""
    return {
        c.name: (bool(c.nullable) and not c.primary_key, _type_key(c.type))
        for c in Base.metadata.tables[table].columns
    }


@pytest.mark.parametrize("table", _TABLES)
def test_migrated_columns_types_and_nullability_match_the_models(scratch, table) -> None:
    """Drift guard: same column names, types, lengths and nullability as the model."""
    url, _engine = scratch
    command.upgrade(_cfg(url), REV)
    migrated = {c["name"]: c for c in sa.inspect(_fresh(url)).get_columns(table)}
    expected = _model_columns(table)
    assert set(migrated) == set(expected), table
    for name, (nullable, type_key) in expected.items():
        assert migrated[name]["nullable"] == nullable, (table, name)
        assert _type_key(migrated[name]["type"]) == type_key, (table, name)


@pytest.mark.parametrize("table", _TABLES)
def test_migrated_unique_constraints_and_indexes_match_the_models(scratch, table) -> None:
    """Drift guard: named UNIQUE constraints and secondary indexes match the models."""
    url, _engine = scratch
    command.upgrade(_cfg(url), REV)
    insp = sa.inspect(_fresh(url))
    model = Base.metadata.tables[table]
    want_uq = {
        (c.name, tuple(col.name for col in c.columns))
        for c in model.constraints
        if isinstance(c, sa.UniqueConstraint)
    }
    got_uq = {(u["name"], tuple(u["column_names"])) for u in insp.get_unique_constraints(table)}
    assert want_uq == got_uq, (table, want_uq, got_uq)
    want_ix = {(i.name, tuple(c.name for c in i.columns), bool(i.unique)) for i in model.indexes}
    got_ix = {
        (i["name"], tuple(i["column_names"]), bool(i["unique"])) for i in insp.get_indexes(table)
    }
    assert want_ix == got_ix, (table, want_ix, got_ix)


_LOOKUP_INDEXES = (
    ("ai_sandbox_audit_events", ("machine_id", "received_at")),
    ("ai_sandbox_policies", ("organization_id",)),
    ("ai_sandbox_policies", ("team_id",)),
    ("ai_sandbox_enrollment_tokens", ("organization_id",)),
    ("ai_sandbox_enrollment_tokens", ("team_id",)),
    ("ai_sandbox_machines", ("organization_id",)),
    ("ai_sandbox_machines", ("team_id",)),
    ("ai_sandbox_policy_revisions", ("organization_id",)),
)


@pytest.mark.parametrize(("table", "columns"), _LOOKUP_INDEXES)
def test_lookup_indexes_exist_in_model_and_migration(scratch, table, columns) -> None:
    """Team deletes and per-org/per-machine reads need these; both schemas must have them."""
    url, _engine = scratch
    command.upgrade(_cfg(url), REV)
    model_cols = {tuple(c.name for c in i.columns) for i in Base.metadata.tables[table].indexes}
    got_cols = {tuple(i["column_names"]) for i in sa.inspect(_fresh(url)).get_indexes(table)}
    assert columns in model_cols, (table, "model")
    assert columns in got_cols, (table, "migration")


def test_binary_path_is_1024_characters_in_model_and_migration(scratch) -> None:
    """Executable paths can exceed 255 characters; both schemas allow 1024."""
    url, _engine = scratch
    command.upgrade(_cfg(url), REV)
    model_type = Base.metadata.tables["ai_sandbox_audit_events"].c.binary_path.type
    got_type = {
        c["name"]: c["type"] for c in sa.inspect(_fresh(url)).get_columns("ai_sandbox_audit_events")
    }["binary_path"]
    assert isinstance(model_type, sa.String) and model_type.length == 1024
    assert isinstance(got_type, sa.String) and got_type.length == 1024


@pytest.mark.parametrize("table", _TABLES)
def test_migrated_foreign_keys_match_the_models(scratch, table) -> None:
    """Drift guard: FK columns, targets and ON DELETE actions match the models."""
    url, _engine = scratch
    command.upgrade(_cfg(url), REV)
    want = {
        (fk.parent.name, fk.column.table.name, fk.column.name, fk.ondelete)
        for fk in Base.metadata.tables[table].foreign_keys
    }
    got = {
        (
            fk["constrained_columns"][0],
            fk["referred_table"],
            fk["referred_columns"][0],
            (fk.get("options") or {}).get("ondelete"),
        )
        for fk in sa.inspect(_fresh(url)).get_foreign_keys(table)
    }
    assert want == got, (table, want, got)


def test_team_fks_restrict_and_policy_revisions_have_no_fk(scratch) -> None:
    """Team deletes never cascade into access rows; revisions outlive a deleted policy."""
    url, _engine = scratch
    command.upgrade(_cfg(url), REV)
    insp = sa.inspect(_fresh(url))
    for table in ("ai_sandbox_machines", "ai_sandbox_enrollment_tokens", "ai_sandbox_policies"):
        team_fk = [f for f in insp.get_foreign_keys(table) if f["referred_table"] == "teams"]
        assert team_fk, table
        assert team_fk[0]["options"]["ondelete"] == "RESTRICT", table
    assert insp.get_foreign_keys("ai_sandbox_policy_revisions") == []


_IMPORT_CHECK = (
    "import {module}; import services.management.app.models_sqlalchemy as m; "
    "assert m.Base.metadata.tables['ai_sandbox_machines'] is not None"
)


def test_models_import_in_either_order_in_fresh_processes() -> None:
    """models_ai_sandbox and models_sqlalchemy import cleanly whichever is loaded first."""
    for module in (
        "services.management.app.models_ai_sandbox",
        "services.management.app.models_sqlalchemy",
    ):
        # Fixed argv (interpreter plus a literal module name); no untrusted input reaches it.
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-c", _IMPORT_CHECK.format(module=module)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (module, proc.stderr[-2000:])


_SCOPE_INDEX = "ix_ai_sandbox_policy_revisions_scope_key"


def _scope_index_columns(url: str) -> list[list[str | None]]:
    """Column lists of every index on the revisions table, found by scope_key lookups."""
    indexes = sa.inspect(_fresh(url)).get_indexes("ai_sandbox_policy_revisions")
    return [i["column_names"] for i in indexes if i["name"] == _SCOPE_INDEX]


def test_revisions_scope_key_index_is_created_and_round_trips(scratch) -> None:
    """Revision history is read by scope_key; the index exists after upgrade and after a re-upgrade.

    Downgrade drops the table, and so the index with it; a fresh upgrade recreates it.
    """
    url, _engine = scratch
    command.upgrade(_cfg(url), REV)
    assert _scope_index_columns(url) == [["scope_key"]]
    command.downgrade(_cfg(url), PREV)
    assert _present(url) == set()
    command.upgrade(_cfg(url), REV)
    assert _scope_index_columns(url) == [["scope_key"]]
