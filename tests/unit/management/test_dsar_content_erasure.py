"""DSAR erasure/export against a real SQLite database.

Proves the GDPR Art. 17 content scrub is scoped strictly to the subject:
another user's rows (including rows attributed to THEIR api keys) are
byte-for-byte unchanged, the audit event rows survive with their action, and
the whole erasure is one transaction (a mid-way failure rolls everything back).

regression: release-audit-2026-09-23
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from penguin_dal.db import DB
from sqlalchemy import create_engine, insert, select

from services.management.app import dsar
from services.management.app.models_sqlalchemy import Base

SUBJECT = 2
OTHER = 3
SUBJECT_KEY = 20
OTHER_KEY = 30
NOW = datetime(2026, 12, 1, 12, 0, 0)


@pytest.fixture
def db(tmp_path) -> Any:
    """Create the full schema in a file-backed SQLite DB and reflect it via penguin-dal."""
    url = f"sqlite:///{tmp_path / 'dsar.db'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    seed(engine)
    engine.dispose()
    return DB(url)


def _row(table: str, **vals: Any) -> dict[str, Any]:
    return dict(table=table, values=vals)


def seed(engine: Any) -> None:
    """Two users, each with an api key, each with content-store rows."""
    t = Base.metadata.tables
    rows = [
        _row("organizations", id=1, name="org-1"),
        _row(
            "users",
            id=SUBJECT,
            username="subject",
            email="s@example.com",
            password_hash="$2b$hash-s",  # noqa: S106 - synthetic fixture hash, not a credential
            role="user",
            organization_id=1,
            enabled=True,
            login_count=0,
            created_at=NOW,
        ),
        _row(
            "users",
            id=OTHER,
            username="other",
            email="o@example.com",
            password_hash="$2b$hash-o",  # noqa: S106 - synthetic fixture hash, not a credential
            role="user",
            organization_id=1,
            enabled=True,
            login_count=0,
            created_at=NOW,
        ),
        _row(
            "api_keys",
            id=SUBJECT_KEY,
            key_id="keysubj",
            key_hash="h-s",
            name="s",
            user_id=SUBJECT,
            organization_id=1,
        ),
        _row(
            "api_keys",
            id=OTHER_KEY,
            key_id="keyother",
            key_hash="h-o",
            name="o",
            user_id=OTHER,
            organization_id=1,
        ),
        # content_filter_audit_log: subject-owned, other-owned, and NULL-user rows via each key
        _row(
            "content_filter_audit_log",
            id=1,
            phase="input",
            user_id=SUBJECT,
            organization_id=1,
            ip_address="10.0.0.1",
            action_taken="block",
            text_sample="secret-s",
            violations_json={"x": 1},
            timestamp=NOW,
        ),
        _row(
            "content_filter_audit_log",
            id=2,
            phase="input",
            user_id=OTHER,
            organization_id=1,
            ip_address="10.0.0.2",
            action_taken="allow",
            text_sample="secret-o",
            violations_json={"y": 2},
            timestamp=NOW,
        ),
        _row(
            "content_filter_audit_log",
            id=3,
            phase="input",
            user_id=None,
            api_key_id=SUBJECT_KEY,
            organization_id=1,
            ip_address="10.0.0.3",
            action_taken="redact",
            text_sample="secret-k-s",
            timestamp=NOW,
        ),
        _row(
            "content_filter_audit_log",
            id=4,
            phase="input",
            user_id=None,
            api_key_id=OTHER_KEY,
            organization_id=1,
            ip_address="10.0.0.4",
            action_taken="block",
            text_sample="secret-k-o",
            timestamp=NOW,
        ),
        # security_logs
        _row(
            "security_logs",
            id=1,
            user_id=SUBJECT,
            ip_address="10.1.0.1",
            prompt_sample="p-s",
            request_hash="h-s",
            threat_type="injection",
            severity="high",
            blocked=True,
            timestamp=NOW,
        ),
        _row(
            "security_logs",
            id=2,
            user_id=OTHER,
            ip_address="10.1.0.2",
            prompt_sample="p-o",
            request_hash="h-o",
            threat_type="injection",
            severity="high",
            blocked=True,
            timestamp=NOW,
        ),
        _row(
            "security_logs",
            id=3,
            user_id=None,
            api_key_id=SUBJECT_KEY,
            ip_address="10.1.0.3",
            prompt_sample="p-k-s",
            threat_type="x",
            severity="low",
            blocked=False,
            timestamp=NOW,
        ),
        _row(
            "security_logs",
            id=4,
            user_id=None,
            api_key_id=OTHER_KEY,
            ip_address="10.1.0.4",
            prompt_sample="p-k-o",
            threat_type="x",
            severity="low",
            blocked=False,
            timestamp=NOW,
        ),
        # memory_embeddings: personal scope for both, plus an org-scope row authored by subject
        _row(
            "memory_embeddings",
            id=1,
            user_id=SUBJECT,
            organization_id=1,
            session_id="s1",
            content="mem-s",
            role="user",
            author_user_id=SUBJECT,
            scope_type="user",
            created_at=NOW,
        ),
        _row(
            "memory_embeddings",
            id=2,
            user_id=OTHER,
            organization_id=1,
            session_id="s2",
            content="mem-o",
            role="user",
            author_user_id=OTHER,
            scope_type="user",
            created_at=NOW,
        ),
        # session_scratchpad
        _row(
            "session_scratchpad",
            id=1,
            org_id=1,
            user_id=SUBJECT,
            session_id="s1",
            key="k",
            value="scratch-s",
            created_at=NOW,
        ),
        _row(
            "session_scratchpad",
            id=2,
            org_id=1,
            user_id=OTHER,
            session_id="s2",
            key="k",
            value="scratch-o",
            created_at=NOW,
        ),
        # conversation_summaries (authored)
        _row(
            "conversation_summaries",
            id=1,
            conversation_id="c1",
            org_id=1,
            summary="sum-s",
            covers_through_turn=1,
            author_user_id=SUBJECT,
            scope_type="session",
        ),
        _row(
            "conversation_summaries",
            id=2,
            conversation_id="c2",
            org_id=1,
            summary="sum-o",
            covers_through_turn=1,
            author_user_id=OTHER,
            scope_type="session",
        ),
        # rag_documents (uploader link only)
        _row(
            "rag_documents",
            id=1,
            organization_id=1,
            collection="kb",
            content="doc-s",
            author_user_id=SUBJECT,
            created_at=NOW,
        ),
        _row(
            "rag_documents",
            id=2,
            organization_id=1,
            collection="kb",
            content="doc-o",
            author_user_id=OTHER,
            created_at=NOW,
        ),
        # local_generation_samples (timing link only)
        _row(
            "local_generation_samples",
            id=1,
            local_deployment_kind=1,
            local_deployment_id=1,
            output_tokens=5,
            generation_ms=10,
            user_id=SUBJECT,
            created_at=NOW,
        ),
        _row(
            "local_generation_samples",
            id=2,
            local_deployment_kind=1,
            local_deployment_id=1,
            output_tokens=5,
            generation_ms=10,
            user_id=OTHER,
            created_at=NOW,
        ),
    ]
    with engine.begin() as conn:
        for r in rows:
            conn.execute(insert(t[r["table"]]).values(**r["values"]))


def _snapshot(db: DB, table: str) -> list[dict[str, Any]]:
    """All rows of ``table`` as dicts, ordered by id."""
    tbl = db.tables[table]
    stmt = select(tbl).order_by(tbl.c.id)
    with db.engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(stmt)]


def _by_id(rows: list[dict[str, Any]], row_id: int) -> dict[str, Any]:
    return next(r for r in rows if r["id"] == row_id)


OTHER_USER_TABLES = (
    "users",
    "content_filter_audit_log",
    "security_logs",
    "memory_embeddings",
    "session_scratchpad",
    "conversation_summaries",
    "rag_documents",
    "local_generation_samples",
)


class TestEraseIsScopedToSubject:
    """Erasure touches only the subject's rows."""

    def test_other_user_rows_unchanged(self, db: DB) -> None:
        """Erasing SUBJECT leaves every OTHER-owned row in every store identical.

        regression: release-audit-2026-09-23
        """
        before = {
            name: [r for r in _snapshot(db, name) if _is_other(name, r)]
            for name in OTHER_USER_TABLES
        }

        dsar.erase_user_records(db, SUBJECT)

        after = {
            name: [r for r in _snapshot(db, name) if _is_other(name, r)]
            for name in OTHER_USER_TABLES
        }
        assert after == before
        assert len(before["content_filter_audit_log"]) == 2  # other-owned + other-key-linked
        assert len(before["security_logs"]) == 2

    def test_subject_identity_tombstoned_and_other_identity_intact(self, db: DB) -> None:
        """The subject's users row is tombstoned; the other user's row is untouched.

        regression: release-audit-2026-09-23
        """
        dsar.erase_user_records(db, SUBJECT)
        users = {r["id"]: r for r in _snapshot(db, "users")}
        assert users[SUBJECT]["username"] == "erased-user-2"
        assert users[SUBJECT]["enabled"] in (False, 0)
        assert users[OTHER]["username"] == "other"
        assert users[OTHER]["email"] == "o@example.com"
        assert users[OTHER]["enabled"] in (True, 1)

    def test_subject_content_scrubbed_and_events_kept(self, db: DB) -> None:
        """Personal columns are nulled for subject rows; event rows and actions survive.

        regression: release-audit-2026-09-23
        """
        dsar.erase_user_records(db, SUBJECT)

        cfal = _snapshot(db, "content_filter_audit_log")
        row1 = _by_id(cfal, 1)
        assert row1["ip_address"] is None
        assert row1["text_sample"] is None
        assert row1["violations_json"] is None
        assert row1["action_taken"] == "block"  # decision kept
        assert row1["phase"] == "input"
        assert row1["timestamp"] is not None
        assert row1["user_id"] == SUBJECT  # linkage kept, identity tombstoned

        sec = _by_id(_snapshot(db, "security_logs"), 1)
        assert sec["ip_address"] is None
        assert sec["prompt_sample"] is None
        assert sec["request_hash"] is None
        assert sec["threat_type"] == "injection"
        assert sec["blocked"] in (True, 1)

    def test_null_user_rows_linked_via_subject_api_key(self, db: DB) -> None:
        """user_id NULL rows are scrubbed only when linked to the SUBJECT's api key.

        regression: release-audit-2026-09-23
        """
        dsar.erase_user_records(db, SUBJECT)

        cfal = _snapshot(db, "content_filter_audit_log")
        assert _by_id(cfal, 3)["ip_address"] is None  # subject key -> scrubbed
        assert _by_id(cfal, 3)["action_taken"] == "redact"
        assert _by_id(cfal, 4)["text_sample"] == "secret-k-o"  # other key -> untouched

        sec = _snapshot(db, "security_logs")
        assert _by_id(sec, 3)["prompt_sample"] is None
        assert _by_id(sec, 4)["prompt_sample"] == "p-k-o"

    def test_personal_rows_removed_and_references_unlinked(self, db: DB) -> None:
        """Personal memory and scratchpad rows are deleted; doc and timing links unlinked.

        regression: release-audit-2026-09-23
        """
        dsar.erase_user_records(db, SUBJECT)

        mem_ids = [r["id"] for r in _snapshot(db, "memory_embeddings")]
        assert mem_ids == [2]
        scratch_ids = [r["id"] for r in _snapshot(db, "session_scratchpad")]
        assert scratch_ids == [2]
        summ_ids = [r["id"] for r in _snapshot(db, "conversation_summaries")]
        assert summ_ids == [2]
        assert _by_id(_snapshot(db, "rag_documents"), 1)["author_user_id"] is None
        assert _by_id(_snapshot(db, "rag_documents"), 1)["content"] == "doc-s"  # org knowledge kept
        assert _by_id(_snapshot(db, "local_generation_samples"), 1)["user_id"] is None

    def test_erasure_is_one_transaction(self, db: DB, monkeypatch: pytest.MonkeyPatch) -> None:
        """A failure after the identity update rolls the whole erasure back.

        regression: release-audit-2026-09-23
        """
        before_users = _snapshot(db, "users")
        before_cfal = _snapshot(db, "content_filter_audit_log")

        def _boom() -> dict[str, Any]:
            raise RuntimeError("simulated mid-erasure failure")

        monkeypatch.setattr(dsar, "content_filter_scrub_values", _boom)
        with pytest.raises(RuntimeError):
            dsar.erase_user_records(db, SUBJECT)

        assert _snapshot(db, "users") == before_users
        assert _snapshot(db, "content_filter_audit_log") == before_cfal


class TestExportIsScopedToSubject:
    """Export returns only the subject's content."""

    def test_export_returns_only_subject_content(self, db: DB) -> None:
        """Export lists the subject's personal rows and none of the other user's.

        regression: release-audit-2026-09-23
        """
        content = dsar.export_content(db, SUBJECT)

        cfal_ids = {r["id"] for r in content["content_filter_audit_log"]}
        assert cfal_ids == {1, 3}  # own user_id row + own api key NULL-user row
        assert {r["id"] for r in content["security_logs"]} == {1, 3}
        assert [r["content"] for r in content["memory_embeddings"]] == ["mem-s"]
        assert [r["value"] for r in content["session_scratchpad"]] == ["scratch-s"]
        assert [r["summary"] for r in content["conversation_summaries"]] == ["sum-s"]
        assert [r["id"] for r in content["rag_documents"]] == [1]
        assert "content" not in content["rag_documents"][0]  # ids/metadata only

    def test_export_contains_no_other_user_text(self, db: DB) -> None:
        """No secret or prompt sample belonging to the other user appears in the export.

        regression: release-audit-2026-09-23
        """
        content = dsar.export_content(db, SUBJECT)
        flat = repr(content)
        for needle in (
            "secret-o",
            "secret-k-o",
            "p-o",
            "p-k-o",
            "mem-o",
            "scratch-o",
            "sum-o",
            "doc-o",
        ):
            assert needle not in flat


class TestManifestDispositions:
    """The DSAR manifest declares a disposition for every entry."""

    def test_every_entry_states_erasure_and_export(self) -> None:
        """Every manifest entry declares its erasure and export disposition.

        regression: release-audit-2026-09-23
        """
        for entry in dsar.data_holding_manifest():
            assert entry["erasure"], entry["table"]
            assert entry["export"], entry["table"]

    def test_content_filter_log_is_marked_pii(self) -> None:
        """content_filter_audit_log is no longer marked as holding no personal data.

        regression: release-audit-2026-09-23
        """
        by_table = {e["table"]: e for e in dsar.data_holding_manifest()}
        assert by_table["content_filter_audit_log"]["contains_pii"] is True
        assert by_table["security_logs"]["contains_pii"] is True

    def test_known_gaps_are_declared_not_omitted(self) -> None:
        """Stores that cannot be erased are listed as NOT HANDLED.

        regression: release-audit-2026-09-23
        """
        by_table = {e["table"]: e for e in dsar.data_holding_manifest()}
        assert by_table["mcp_user_links"]["erasure"].startswith("NOT HANDLED")
        assert by_table["ailb_usage_records"]["erasure"].startswith("NOT HANDLED")
        assert "NOT HANDLED" in by_table["memory_embeddings"]["erasure"]


def _is_other(table: str, row: dict[str, Any]) -> bool:
    """True when a row belongs to OTHER (directly or via OTHER_KEY)."""
    if table == "users":
        return row["id"] == OTHER
    if table in ("content_filter_audit_log", "security_logs"):
        return row["user_id"] == OTHER or (
            row["user_id"] is None and row["api_key_id"] == OTHER_KEY
        )
    if table == "memory_embeddings":
        return row["user_id"] == OTHER
    if table == "session_scratchpad":
        return row["user_id"] == OTHER
    if table == "conversation_summaries":
        return row["author_user_id"] == OTHER
    if table == "rag_documents":
        return row["author_user_id"] == OTHER
    if table == "local_generation_samples":
        return row["user_id"] == OTHER
    return False
