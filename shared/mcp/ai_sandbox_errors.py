"""Errors the AI sandbox admin adapter raises, and the driver conflict test.

Messages name the scope or field and never carry a document, a hash or driver text.
"""

from __future__ import annotations

from typing import Any


class AiSandboxNotFoundError(LookupError):
    """The named organisation, team, machine, sandbox or policy does not exist."""


class AiSandboxConflictError(RuntimeError):
    """A write cannot apply: a stale revision, a stopped or revoked target, or a race."""


class AiSandboxStoredPolicyError(RuntimeError):
    """A stored policy no longer parses. The layer is never skipped, so the read fails."""

    def __init__(self, scope_key: str, path: str) -> None:
        """Name the stored scope and the field path, never the value."""
        super().__init__(f"stored ai sandbox policy {scope_key} is invalid at {path}")
        self.scope_key = scope_key
        self.path = path


_UNIQUE_OR_FK_SQLSTATES = frozenset({"23505", "23503"})
_MYSQL_CONFLICT_ERRNOS = frozenset({1062, 1451, 1452})
_SQLITE_MARKERS = ("UNIQUE constraint failed", "FOREIGN KEY constraint failed")


def is_expected_conflict(exc: BaseException) -> bool:
    """True for a unique or foreign-key conflict. The driver's code decides, text is last.

    A PyMySQL errno comes first, then a PostgreSQL SQLSTATE, then SQLite's fixed markers.
    """
    orig: Any = getattr(exc, "orig", None)
    if orig is None:
        return False
    errno = orig.args[0] if getattr(orig, "args", None) else None
    if isinstance(errno, int) and errno in _MYSQL_CONFLICT_ERRNOS:
        return True
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate in _UNIQUE_OR_FK_SQLSTATES:
        return True
    text = str(orig)
    return any(marker in text for marker in _SQLITE_MARKERS)
