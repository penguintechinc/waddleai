"""AI sandbox policy API: database error mapping and the missing-organisation refusal.

Split from ``test_ai_sandbox_policies_edge.py`` to keep each module under the size limit. Every
failure is injected through a SQLAlchemy ``before_cursor_execute`` listener against the real
``team_world`` database. Each test also checks that the canary document text is absent from the
response and from every log line.
"""

import logging
from unittest.mock import patch

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError

from services.management.app.api.v1._ai_sandbox_common import classify_db_error
from tests.unit.management.ai_sandbox_fixtures import (
    _BASE,
    _ORG_DOC,
    _admin,
    _flag_on,  # noqa: F401
    _policy_row,
    _put,
    _rows,
)

# ---------------------------------------------------------------------------
# Missing organisation, database error mapping
# ---------------------------------------------------------------------------

_LOG_MARKER = "canary-marker-7f3a"  # a valid credential name that must never reach a log


async def test_non_admin_without_organisation_is_403_on_every_route(
    real_db_client, rm_headers, team_world
) -> None:
    """A non-admin whose token carries no organisation gets 403 on all five routes.

    Real tokens cannot reach this branch: the auth layer requires an integer ``tenant`` claim
    and answers 401 without one. So the organisation lookup is patched to None here, which
    tests the route's mapping of ``NoOrganisationError``.
    """
    w = team_world
    headers = rm_headers()
    with patch("services.management.app.api.v1._ai_sandbox_common.token_org_id", return_value=None):
        responses = await _five_routes(real_db_client, headers, w)
    assert [r.status_code for r in responses] == [403, 403, 403, 403, 403]


async def _five_routes(real_db_client, headers, w) -> list:
    """Send one request to each of the five policy routes."""
    return [
        await real_db_client.get(f"{_BASE}/policies", headers=headers),
        await _put(
            real_db_client,
            headers,
            {"scope_type": "org", "organization_id": w.org["a"], "document": _ORG_DOC},
        ),
        await real_db_client.delete(f"{_BASE}/policies/1", headers=headers),
        await real_db_client.get(f"{_BASE}/policies/1/revisions", headers=headers),
        await real_db_client.get(
            f"{_BASE}/policies/effective?organization_id={w.org['a']}", headers=headers
        ),
    ]


@pytest.mark.parametrize(
    ("make_exc", "expected_class", "status", "error"),
    [
        (
            lambda s, p: OperationalError(s, p, Exception("simulated outage")),
            "OperationalError",
            503,
            "Policy store unavailable",
        ),
        (
            lambda s, p: SQLAlchemyError(f"simulated failure {p!r}"),
            "SQLAlchemyError",
            500,
            "Policy store error",
        ),
        (
            lambda s, p: IntegrityError(
                s,
                p,
                Exception("NOT NULL constraint failed: ai_sandbox_policy_revisions.created_at"),
            ),
            "IntegrityError",
            500,
            "Policy store error",
        ),
    ],
)
async def test_db_errors_map_to_fixed_responses_without_document_text(
    real_db_client, team_headers, team_world, caplog, make_exc, expected_class, status, error
) -> None:
    """503 for an outage, 500 for other failures and for an unexpected integrity error.

    The document text is in the exception (SQLAlchemy puts parameters in its message), so the
    marker must be absent from the response and from every log line.
    """
    w = team_world
    body = {
        "scope_type": "org",
        "organization_id": w.org["a"],
        "document": {"version": 1, "credentials": [_LOG_MARKER]},
    }

    def _fail(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("INSERT INTO AI_SANDBOX_POLICY_REVISIONS"):
            raise make_exc(statement, params)

    event.listen(w.db.engine, "before_cursor_execute", _fail)
    with caplog.at_level(logging.ERROR):
        try:
            resp = await _put(real_db_client, _admin(team_headers), body)
        finally:
            event.remove(w.db.engine, "before_cursor_execute", _fail)
    assert resp.status_code == status
    assert await resp.get_json() == {"error": error}
    assert _LOG_MARKER not in await resp.get_data(as_text=True)
    assert _LOG_MARKER not in caplog.text
    assert expected_class in caplog.text
    assert _rows(w, "ai_sandbox_policies") == []


async def test_delete_db_error_is_500_without_text(
    real_db_client, team_headers, team_world, caplog
) -> None:
    """A non-outage database failure on delete is a fixed 500; nothing from the row is logged."""
    w = team_world
    headers = _admin(team_headers)
    created = await _put(
        real_db_client,
        headers,
        {
            "scope_type": "org",
            "organization_id": w.org["a"],
            "document": {"version": 1, "credentials": [_LOG_MARKER]},
        },
    )
    policy_id = (await created.get_json())["data"]["id"]

    def _fail(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("DELETE FROM AI_SANDBOX_POLICIES "):
            raise SQLAlchemyError(f"simulated failure {params!r}")

    event.listen(w.db.engine, "before_cursor_execute", _fail)
    with caplog.at_level(logging.ERROR):
        try:
            resp = await real_db_client.delete(f"{_BASE}/policies/{policy_id}", headers=headers)
        finally:
            event.remove(w.db.engine, "before_cursor_execute", _fail)
    assert resp.status_code == 500
    assert await resp.get_json() == {"error": "Policy store error"}
    assert _LOG_MARKER not in caplog.text
    assert "SQLAlchemyError" in caplog.text
    assert _policy_row(w, f"org:{w.org['a']}") is not None


# ---------------------------------------------------------------------------
# classify_db_error: one case per driver error shape
# ---------------------------------------------------------------------------


class _DriverError(Exception):
    """A stand-in DBAPI error. ``pgcode`` mimics psycopg2; ``args`` mimics pymysql and sqlite."""

    def __init__(self, *args: object, pgcode: str | None = None) -> None:
        super().__init__(*args)
        if pgcode is not None:
            self.pgcode = pgcode


def _integrity(orig: BaseException) -> IntegrityError:
    """Wrap a driver error the way SQLAlchemy does for a failed write."""
    return IntegrityError("INSERT INTO t VALUES (?)", (_LOG_MARKER,), orig)


@pytest.mark.parametrize(
    ("orig", "status"),
    [
        # PostgreSQL: the SQLSTATE decides, and the text is never read.
        (_DriverError("duplicate key", pgcode="23505"), 409),
        (_DriverError("fk violation", pgcode="23503"), 409),
        (
            _DriverError(f"UNIQUE constraint failed: {_LOG_MARKER}", pgcode="23502"),
            500,
        ),
        # pymysql: the errno in args[0] decides. 1062 duplicate entry, 1451/1452 foreign key.
        (_DriverError(1062, f"Duplicate entry '{_LOG_MARKER}'"), 409),
        (_DriverError(1451, "Cannot delete or update a parent row"), 409),
        (_DriverError(1452, "Cannot add or update a child row"), 409),
        (_DriverError(1048, "Column 'document' cannot be null"), 500),
        (_DriverError(1048, f"UNIQUE constraint failed: {_LOG_MARKER}"), 500),
        # SQLite carries no code, so the message text is the only signal.
        (_DriverError("UNIQUE constraint failed: ai_sandbox_policies.scope_key"), 409),
        (_DriverError("FOREIGN KEY constraint failed"), 409),
        (_DriverError("NOT NULL constraint failed: ai_sandbox_policy_revisions.created_at"), 500),
    ],
)
def test_classify_integrity_error_by_driver_shape(orig: BaseException, status: int) -> None:
    """Only the expected unique and foreign-key conflicts are 409. Everything else is 500."""
    got_status, message = classify_db_error(_integrity(orig), "test")
    assert got_status == status
    assert message == (
        "Revision conflict; reload the policy and retry" if status == 409 else "Policy store error"
    )
    assert _LOG_MARKER not in message
