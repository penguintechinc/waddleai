"""Integration tests for Alembic migration 035, ORM models, and DSAR registration."""

from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.orm import Session

from services.management.app.dsar import data_holding_manifest
from services.management.app.models_sqlalchemy import (
    Base,
    EphemeralSession,
    GitSyncStatus,
    Organization,
    SessionStatus,
    User,
    WorkflowDefinition,
    WorkflowGitRepo,
    WorkflowMode,
    WorkflowRevision,
    WorkflowRun,
    WorkflowRunStatus,
)

REPO = Path(__file__).resolve().parents[2]
MIGRATION_PATH = REPO / "services/management/alembic/versions/035_ephemeral_sessions_workflows.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location("mig_035", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_035_upgrade_downgrade_round_trip(tmp_path: Path) -> None:
    """Upgrade creates all 5 tables; downgrade drops them; re-upgrade succeeds."""
    db_path = tmp_path / "mig035.db"
    engine = sa.create_engine(f"sqlite:///{db_path}")

    # Create referenced parent tables first (organizations, teams, users).
    for model_tbl in (
        Base.metadata.tables["organizations"],
        Base.metadata.tables["teams"],
        Base.metadata.tables["users"],
    ):
        model_tbl.create(engine, checkfirst=True)

    mig = _load_migration()
    expected = {
        "ephemeral_sessions",
        "workflow_git_repos",
        "workflow_definitions",
        "workflow_revisions",
        "workflow_runs",
    }

    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.upgrade()
            conn.commit()
        assert expected <= set(sa.inspect(conn).get_table_names())

        # Re-running upgrade must be idempotent.
        with Operations.context(ctx):
            mig.upgrade()
            conn.commit()

        with Operations.context(ctx):
            mig.downgrade()
            conn.commit()
        assert not (expected & set(sa.inspect(conn).get_table_names()))

        with Operations.context(ctx):
            mig.upgrade()
            conn.commit()
        assert expected <= set(sa.inspect(conn).get_table_names())


def test_orm_round_trip_and_dsar_manifest(tmp_path: Path) -> None:
    """All 5 new ORM models round-trip cleanly and DSAR manifest declares them."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'orm035.db'}")
    Base.metadata.create_all(engine)

    with Session(engine) as sess:
        org = Organization(name="acme")
        sess.add(org)
        sess.flush()

        user = User(
            username="alice",
            email="alice@example.com",
            password_hash="test-placeholder-not-a-secret",  # noqa: S106
            role="user",
            organization_id=org.id,
        )
        sess.add(user)
        sess.flush()

        es = EphemeralSession(
            organization_id=org.id,
            user_id=user.id,
            model="granite-4.0",
            ttl_seconds=3600,
            status=int(SessionStatus.ACTIVE),
            expires_at=datetime.utcnow() + timedelta(hours=1),
        )
        repo = WorkflowGitRepo(
            organization_id=org.id,
            name="team-workflows",
            repo_url="https://git.example.com/acme/workflows.git",
            last_sync_status=int(GitSyncStatus.OK),
            created_by=user.id,
        )
        sess.add_all([es, repo])
        sess.flush()

        wf = WorkflowDefinition(
            organization_id=org.id,
            git_repo_id=repo.id,
            slug="issue-triage",
            name="Issue Triage",
            mode=int(WorkflowMode.WORKLOAD),
            created_by=user.id,
        )
        sess.add(wf)
        sess.flush()

        rev = WorkflowRevision(
            workflow_id=wf.id,
            organization_id=org.id,
            version=1,
            manifest_digest="a" * 64,
            manifest_yaml="apiVersion: waddleai.penguintech.io/v1alpha1",
            created_by=user.id,
        )
        sess.add(rev)
        sess.flush()

        run = WorkflowRun(
            workflow_id=wf.id,
            revision_id=rev.id,
            organization_id=org.id,
            triggered_by=user.id,
            status=int(WorkflowRunStatus.QUEUED),
        )
        sess.add(run)
        sess.commit()

        assert len(es.public_id) == 36
        assert len(run.public_id) == 36

    manifest_tables = {item["table"]: item for item in data_holding_manifest()}
    for tbl in (
        "ephemeral_sessions",
        "workflow_definitions",
        "workflow_revisions",
        "workflow_runs",
    ):
        assert tbl in manifest_tables
        assert manifest_tables[tbl]["contains_pii"] is False
