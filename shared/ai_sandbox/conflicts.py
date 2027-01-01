"""The one driver-conflict test for AI sandbox writes, shared by management and MCP.

A write that hits a unique or foreign-key conflict is an expected 409 or a refusal. Everything
else is a failure. The driver's code decides: a PyMySQL errno first, then a PostgreSQL SQLSTATE.
Message text is read only when there is no code at all (SQLite). The driver's text is never
logged or returned by callers of this function.
"""

from __future__ import annotations

from typing import Any

_EXPECTED_CONFLICT_SQLSTATES = frozenset({"23505", "23503"})  # unique_violation, foreign_key
_EXPECTED_MYSQL_ERRNOS = frozenset({1062, 1451, 1452})  # duplicate entry, foreign key parent/child
_SQLITE_CONFLICT_TEXT = ("UNIQUE constraint failed", "FOREIGN KEY constraint failed")


def is_expected_conflict(exc: BaseException) -> bool:
    """True for the unique or foreign-key conflicts a write can legitimately hit.

    The errno must be checked before the SQLSTATE. PyMySQL gives duplicate entry, foreign key
    and NOT NULL failures the same SQLSTATE, "23000", so only the errno tells them apart.
    """
    orig: Any = getattr(exc, "orig", None)
    args = getattr(orig, "args", ())
    if args and type(args[0]) is int:  # PyMySQL: errno is the first argument
        return args[0] in _EXPECTED_MYSQL_ERRNOS
    sqlstate = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    if isinstance(sqlstate, str):
        return sqlstate in _EXPECTED_CONFLICT_SQLSTATES
    text = str(orig) if orig is not None else ""
    return any(marker in text for marker in _SQLITE_CONFLICT_TEXT)
